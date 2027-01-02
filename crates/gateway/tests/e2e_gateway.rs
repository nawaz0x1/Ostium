//! End-to-end integration tests for the Rust `ostium-gateway` data plane:
//! - Automatic upstream `/models` price checking + percentage markup (`20%` / `25%`), multi-provider
//!   `Max` basis, missing-upstream-cost `$0` guard, and instant RedPill `/v1/models` + `ETag` updates.
//! - OpenAI `/v1/chat/completions` JSON + SSE streaming with `cached_tokens`, conversation-scoped
//!   cache-affinity sticky routing across turns, and pre-first-byte failover + affinity re-binding.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use axum::Router;
use axum::extract::State;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use ostium_core::pricing::AutoPriceBasis;
use ostium_gateway::sync::sync_provider_prices_via_http;
use ostium_gateway::{GatewayState, build_gateway_router};
use ostium_store::OstiumStore;
use ostium_store::crypto::EncryptionKey;
use ostium_store::models::{ModelFixedMarkupOverrides, Role};
use reqwest::Client;
use serde_json::{Value, json};
use tokio::net::TcpListener;
use tokio::sync::RwLock;

#[derive(Clone)]
struct MockUpstreamState {
    name: &'static str,
    fail_chat: Arc<AtomicBool>,
    chat_hits: Arc<AtomicUsize>,
    models_payload: Arc<RwLock<Value>>,
}

async fn mock_models_handler(State(st): State<MockUpstreamState>) -> impl IntoResponse {
    let payload = st.models_payload.read().await.clone();
    (StatusCode::OK, axum::Json(payload))
}

async fn mock_chat_handler(
    State(st): State<MockUpstreamState>,
    axum::Json(body): axum::Json<Value>,
) -> Response {
    st.chat_hits.fetch_add(1, Ordering::SeqCst);
    if st.fail_chat.load(Ordering::SeqCst) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            axum::Json(json!({ "error": { "message": "upstream down" } })),
        )
            .into_response();
    }

    let is_stream = body
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    if is_stream {
        let sse = format!(
            "data: {{\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"choices\":[{{\"index\":0,\"delta\":{{\"role\":\"assistant\",\"content\":\"hello from {}\"}}}}]}}\n\n\
             data: {{\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"choices\":[{{\"index\":0,\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\n\n\
             data: {{\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"choices\":[],\"usage\":{{\"prompt_tokens\":100,\"completion_tokens\":25,\"total_tokens\":125,\"prompt_tokens_details\":{{\"cached_tokens\":80}}}}}}\n\n\
             data: [DONE]\n\n",
            st.name
        );
        (StatusCode::OK, [("content-type", "text/event-stream")], sse).into_response()
    } else {
        (
            StatusCode::OK,
            axum::Json(json!({
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [{
                    "index": 0,
                    "message": { "role": "assistant", "content": format!("reply from {}", st.name) },
                    "finish_reason": "stop"
                }],
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 50,
                    "total_tokens": 250,
                    "prompt_tokens_details": { "cached_tokens": 150 }
                }
            })),
        )
            .into_response()
    }
}

async fn spawn_server(app: Router) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    format!("http://{addr}")
}

#[tokio::test]
async fn e2e_auto_price_check_percentage_markup_affinity_and_failover() {
    // Mock upstreams bind to loopback; explicitly permit private upstreams for this test.
    unsafe {
        std::env::set_var("OSTIUM_ALLOW_PRIVATE_UPSTREAMS", "1");
    }
    // 1. Spin up two mock upstream providers reporting per-token prices on GET /v1/models
    let up_a = MockUpstreamState {
        name: "prov-a",
        fail_chat: Arc::new(AtomicBool::new(false)),
        chat_hits: Arc::new(AtomicUsize::new(0)),
        models_payload: Arc::new(RwLock::new(json!({
            "object": "list",
            "data": [{
                "id": "deepseek/deepseek-v4.1-flash",
                "name": "DeepSeek V4.1 Flash",
                "context_length": 1048576,
                "pricing": {
                    "prompt": "0.0000001",          // $0.10 / 1M = 100 nano
                    "completion": "0.0000004",      // $0.40 / 1M = 400 nano
                    "input_cache_read": "0.00000001" // $0.01 / 1M = 10 nano
                }
            }]
        }))),
    };
    let up_b = MockUpstreamState {
        name: "prov-b",
        fail_chat: Arc::new(AtomicBool::new(false)),
        chat_hits: Arc::new(AtomicUsize::new(0)),
        models_payload: Arc::new(RwLock::new(json!({
            "object": "list",
            "data": [{
                "id": "ds-v4.1-flash",
                "pricing": {
                    "prompt": "0.00000012",         // $0.12 / 1M = 120 nano (higher of the two!)
                    "completion": "0.0000005",      // $0.50 / 1M = 500 nano
                    "input_cache_read": "0.00000002" // $0.02 / 1M = 20 nano
                }
            }]
        }))),
    };

    let url_a = spawn_server(
        Router::new()
            .route("/v1/models", get(mock_models_handler))
            .route("/v1/chat/completions", post(mock_chat_handler))
            .with_state(up_a.clone()),
    )
    .await;
    let url_b = spawn_server(
        Router::new()
            .route("/v1/models", get(mock_models_handler))
            .route("/v1/chat/completions", post(mock_chat_handler))
            .with_state(up_b.clone()),
    )
    .await;

    // 2. Initialize shared SQLite store + Gateway server
    let enc = EncryptionKey::from_secret_str("e2e-master-secret").unwrap();
    let store = OstiumStore::connect("sqlite::memory:", enc).await.unwrap();
    let admin = store
        .seed_admin_if_needed("admin@ostium.test", "supersecret123")
        .await
        .unwrap();
    // Keep this end-to-end test in explicit shadow mode (default is live billing).
    store
        .update_settings(admin.id, &[("shadow_billing_enabled", "true")], None)
        .await
        .unwrap();

    let prov_a = store
        .create_provider(
            admin.id,
            "Provider A",
            "prov-a",
            &format!("{url_a}/v1"),
            "sk-up-a",
            15_000,
            true,
            true,
        )
        .await
        .unwrap();
    let prov_b = store
        .create_provider(
            admin.id,
            "Provider B",
            "prov-b",
            &format!("{url_b}/v1"),
            "sk-up-b",
            15_000,
            true,
            true,
        )
        .await
        .unwrap();

    let http = Client::new();
    sync_provider_prices_via_http(&http, &store, prov_a.id, false, Some(admin.id))
        .await
        .unwrap();
    sync_provider_prices_via_http(&http, &store, prov_b.id, false, Some(admin.id))
        .await
        .unwrap();

    let pms = store.list_provider_models().await.unwrap();
    let pm_a = pms.iter().find(|m| m.provider_id == prov_a.id).unwrap();
    let pm_b = pms.iter().find(|m| m.provider_id == prov_b.id).unwrap();

    // 3. Create public model with auto_markup_enabled = true, 50% markup (5000 bps),
    // PLUS fixed-point add-ons: +$0.04/1M in (40 nano), +$0.15/1M out (150 nano), +$0.005/1M cached (5 nano)
    let model_id = store
        .create_public_model(
            admin.id,
            "deepseek-v4.1-flash",
            "DeepSeek V4.1 Flash",
            Some("Fast coding model"),
            Some(1_048_576),
            Some(65_536),
            None,
            None,
            true,
            Some(5000), // +50% markup
            ModelFixedMarkupOverrides {
                input_nano: Some(40),       // +$0.04 / 1M
                output_nano: Some(150),     // +$0.15 / 1M
                cached_input_nano: Some(5), // +$0.005 / 1M
                cache_write_nano: None,
            },
            AutoPriceBasis::Max,
            true,
            1,
        )
        .await
        .unwrap();

    store
        .upsert_model_target(admin.id, model_id, pm_a.id, 60, 0, true)
        .await
        .unwrap();
    store
        .upsert_model_target(admin.id, model_id, pm_b.id, 40, 0, true)
        .await
        .unwrap();

    let gw_state = GatewayState::new(store.clone()).await.unwrap();
    let gw_url = spawn_server(build_gateway_router(gw_state)).await;

    // 4. Verify unauthenticated GET /v1/models returns RedPill-style prices = Max(prov_a, prov_b) * 1.50 + fixed
    // Max cost = (120, 500, 20) nano
    // * 1.50   = (180, 750, 30) nano
    // + fixed  = (180+40, 750+150, 30+5) = (220, 900, 35) nano = ($0.22, $0.9, $0.035 per 1M)
    let models_res = http
        .get(format!("{gw_url}/v1/models"))
        .send()
        .await
        .unwrap();
    assert_eq!(models_res.status(), StatusCode::OK);
    let etag1 = models_res
        .headers()
        .get("etag")
        .unwrap()
        .to_str()
        .unwrap()
        .to_string();
    let models_body: Value = models_res.json().await.unwrap();
    assert_eq!(models_body["data"][0]["id"], "deepseek-v4.1-flash");
    assert_eq!(models_body["data"][0]["pricing"]["prompt"], "0.00000022");
    assert_eq!(models_body["data"][0]["pricing"]["completion"], "0.0000009");
    assert_eq!(
        models_body["data"][0]["pricing"]["input_cache_read"],
        "0.000000035"
    );
    assert_eq!(
        models_body["data"][0]["pricing_per_million"]["prompt"],
        "0.22"
    );
    assert_eq!(
        models_body["data"][0]["pricing_per_million"]["completion"],
        "0.9"
    );
    // Ensure zero provider leakage
    let raw_models_str = models_body.to_string();
    assert!(!raw_models_str.contains("prov-a"));
    assert!(!raw_models_str.contains("prov-b"));

    // ETag conditional GET returns 304 Not Modified
    let cached_res = http
        .get(format!("{gw_url}/v1/models"))
        .header("If-None-Match", &etag1)
        .send()
        .await
        .unwrap();
    assert_eq!(cached_res.status(), StatusCode::NOT_MODIFIED);

    // 5. Upstream Provider B raises prompt price from $0.12/1M -> $0.20/1M (200 nano);
    // re-running price sync automatically updates public price to 200 * 1.50 + 40 = 340 nano ($0.34/1M)!
    *up_b.models_payload.write().await = json!({
        "object": "list",
        "data": [{
            "id": "ds-v4.1-flash",
            "pricing": {
                "prompt": "0.0000002",
                "completion": "0.0000005",
                "input_cache_read": "0.00000002"
            }
        }]
    });
    let sync_rep = sync_provider_prices_via_http(&http, &store, prov_b.id, false, None)
        .await
        .unwrap();
    assert_eq!(sync_rep.reprice.models_repriced, 1);

    let models_res2 = http
        .get(format!("{gw_url}/v1/models/deepseek-v4.1-flash"))
        .header("If-None-Match", &etag1)
        .send()
        .await
        .unwrap();
    assert_eq!(models_res2.status(), StatusCode::OK);
    let m2_json: Value = models_res2.json().await.unwrap();
    assert_eq!(m2_json["pricing_per_million"]["prompt"], "0.34");

    // 6. Create user + API key and test sticky cache-affinity routing + failover + SSE streaming
    let customer = store
        .create_user("alice@example.com", "alicepass123", Role::User, true)
        .await
        .unwrap();
    let (_key_meta, raw_api_key) = store
        .create_api_key(customer.id, "Claude Code", None, None, None)
        .await
        .unwrap();

    // Turn 1: establishes sticky affinity binding for session "conv-42"
    let chat1 = http
        .post(format!("{gw_url}/v1/chat/completions"))
        .bearer_auth(&raw_api_key)
        .header("X-Ostium-Session", "conv-42")
        .json(&json!({
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "Hello turn 1"}]
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(chat1.status(), StatusCode::OK);
    assert!(chat1.headers().get("X-Ostium-Request-Id").is_some());
    assert!(chat1.headers().get("X-Gateway-Provider").is_none());
    let chat1_json: Value = chat1.json().await.unwrap();
    let first_reply = chat1_json["choices"][0]["message"]["content"]
        .as_str()
        .unwrap()
        .to_string();
    let pinned_to_a = first_reply.contains("prov-a");

    // Turn 2..5 with the same session stick 100% to the same upstream provider!
    for turn in 2..=5 {
        let res = http
            .post(format!("{gw_url}/v1/chat/completions"))
            .bearer_auth(&raw_api_key)
            .header("X-Ostium-Session", "conv-42")
            .json(&json!({
                "model": "deepseek-v4.1-flash",
                "messages": [{"role": "user", "content": format!("Turn {turn}")}]
            }))
            .send()
            .await
            .unwrap();
        let j: Value = res.json().await.unwrap();
        assert_eq!(j["choices"][0]["message"]["content"], first_reply);
    }

    // Now break the pinned provider -> gateway fails over seamlessly before first byte
    // AND re-binds "conv-42" to the surviving fallback provider!
    if pinned_to_a {
        up_a.fail_chat.store(true, Ordering::SeqCst);
    } else {
        up_b.fail_chat.store(true, Ordering::SeqCst);
    }

    let stream_res = http
        .post(format!("{gw_url}/v1/chat/completions"))
        .bearer_auth(&raw_api_key)
        .header("X-Ostium-Session", "conv-42")
        .json(&json!({
            "model": "deepseek-v4.1-flash",
            "stream": true,
            "messages": [{"role": "user", "content": "Stream after failover"}]
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(stream_res.status(), StatusCode::OK);
    let sse_text = stream_res.text().await.unwrap();
    let expected_fallback_name = if pinned_to_a { "prov-b" } else { "prov-a" };
    assert!(sse_text.contains(expected_fallback_name));

    // Allow background spawn after stream EOF to flush usage_event
    tokio::time::sleep(std::time::Duration::from_millis(60)).await;

    let events = store
        .list_usage_events_for_user(customer.id, 20)
        .await
        .unwrap();
    assert_eq!(events.len(), 6);
    // Most recent event is the streaming failover request:
    // prompt=100, cached=80 -> uncached input=20, cached=80, output=25
    assert!(events[0].stream);
    assert_eq!(events[0].input_tokens, 20);
    assert_eq!(events[0].cached_input_tokens, 80);
    assert_eq!(events[0].output_tokens, 25);
    assert_eq!(events[0].affinity_status.as_deref(), Some("fallback"));
    // Sell rates were (340, 900, 35): 20*340 + 80*35 + 25*900 = 6800 + 2800 + 22500 = 32_100 nano
    assert_eq!(events[0].charge_nano, 32_100);
}
