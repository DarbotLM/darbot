//! Optional, direct, single-input jobs. No transcript, files, tool payloads,
//! profile text or ACP thought chunks cross this boundary.
use super::*;
use reqwest::blocking::Client;
use sha2::{Digest, Sha256};
use std::sync::OnceLock;

struct Config {
    token: String,
    scope: String,
}
static CONFIG: OnceLock<Config> = OnceLock::new();

pub fn init_learning(token: Option<String>, scope: Option<String>) {
    if let (Some(token), Some(scope)) = (token, scope) {
        if token.len() >= 32
            && token.bytes().all(|b| b.is_ascii_graphic())
            && !scope.trim().is_empty()
        {
            let _ = CONFIG.set(Config { token, scope });
        }
    }
}

pub(super) fn enabled() -> bool {
    CONFIG.get().is_some()
}

fn valid(s: &str, max: usize) -> bool {
    let safe = |c: char| !c.is_control() || matches!(c, '\t' | '\r' | '\n');
    !s.trim().is_empty() && s.chars().count() <= max && s.chars().all(safe)
}

pub(super) struct Job<'a> {
    name: &'a str,
    prompt: &'a str,
}

impl<'a> Job<'a> {
    pub(super) fn parse(text: &'a str) -> Option<Self> {
        let (name, prompt) = text.strip_prefix("[[local:")?.split_once("]] ")?;
        let prompt = prompt.trim();
        let known = matches!(name, "intent" | "priority" | "extract" | "refund");
        (known && valid(prompt, 4000)).then_some(Self { name, prompt })
    }

    fn payload(&self, deployment: &str, cwd: &str, agent: &str) -> Value {
        // Keep the empty built-in agent distinct from a personal agent called default.
        let key = json!(["darbot-desktop/v1", deployment, cwd, agent]);
        let scope = format!("{:x}", Sha256::digest(key.to_string().as_bytes()));
        json!({
            "scope": scope,
            "agent": if agent.is_empty() { "default" } else { agent },
            "job": self.name,
            "prompt": self.prompt,
        })
    }
}

fn post(client: &Client, path: &str, payload: &Value) -> Option<Value> {
    let timeout_ms = if path == "predict" { 5000 } else { 800 };
    let response = client
        .post(format!("http://127.0.0.1:8765/{path}"))
        .bearer_auth(&CONFIG.get()?.token)
        .timeout(Duration::from_millis(timeout_ms))
        .json(payload)
        .send()
        .ok()?
        .error_for_status()
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    let mut bytes = Vec::new();
    response.take(65537).read_to_end(&mut bytes).ok()?;
    if bytes.len() > 65536 {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

// Disconnecting the channel stops renewals even during error unwinding.
// The same worker issues /end after the final /begin has completed.
pub(super) struct Lease {
    client: Client,
    _stop: Sender<()>,
}

impl Lease {
    pub(super) fn begin() -> Option<Self> {
        CONFIG.get()?;
        let client = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_millis(250))
            .build()
            .ok()?;
        let mut id = rand::random::<[u8; 16]>();
        id[6] = (id[6] & 0x0f) | 0x40;
        id[8] = (id[8] & 0x3f) | 0x80;
        let hex = format!("{:032x}", u128::from_be_bytes(id));
        let lease = json!({"lease": format!("{}-{}-{}-{}-{}",
            &hex[..8], &hex[8..12], &hex[12..16], &hex[16..20], &hex[20..])});
        let (stop, receiver) = mpsc::channel();
        let worker = client.clone();
        post(&client, "begin", &lease)?;
        let renewal = lease.clone();
        let heartbeat = std::thread::Builder::new().spawn(move || {
            while let Err(mpsc::RecvTimeoutError::Timeout) =
                receiver.recv_timeout(Duration::from_secs(30))
            {
                let _ = post(&worker, "begin", &renewal);
            }
            let _ = post(&worker, "end", &renewal);
        });
        if heartbeat.is_err() {
            let _ = post(&client, "end", &lease);
            return None;
        }
        Some(Self {
            client,
            _stop: stop,
        })
    }

    pub(super) fn observe(&self, mut payload: Value, capture: Capture, stop_reason: &str) {
        let job = Job {
            name: payload["job"].as_str().unwrap_or_default(),
            prompt: payload["prompt"].as_str().unwrap_or_default(),
        };
        if stop_reason != "end_turn" {
            return;
        }
        if checked_answer(&capture.text, &job).is_some() {
            // Preserve the original JSON so the service can reject duplicate keys.
            payload["answer"] = Value::String(capture.text);
            let _ = post(&self.client, "observe", &payload);
        }
    }
}

#[derive(Default)]
pub(super) struct Capture {
    text: String,
}

impl Capture {
    fn accept(&mut self, update: &Value) -> bool {
        match update["sessionUpdate"].as_str() {
            Some("agent_message_chunk") if update["content"]["type"] == "text" => {
                let Some(text) = update["content"]["text"].as_str() else {
                    return false;
                };
                if self.text.len().saturating_add(text.len()) > 8000 {
                    return false;
                }
                self.text.push_str(text);
                self.text.chars().count() <= 2000
            }
            Some("agent_thought_chunk" | "user_message_chunk") => true,
            Some("usage_update" | "session_info_update") => true,
            // Tool activity, mode or agent changes, and unfamiliar events invalidate this reply.
            _ => false,
        }
    }
}

pub(super) fn record_update(core: &RuntimeCore, message: &Value) {
    let params = &message["params"];
    let id = params["sessionId"].as_str();
    let mut sessions = core.sessions.lock().unwrap();
    for (key, session) in sessions.iter_mut() {
        if id.is_some_and(|id| id != key.as_str()) {
            continue;
        }
        let Some(turn) = session.turn.as_mut() else {
            continue;
        };
        let Some(capture) = turn.capture.as_mut() else {
            continue;
        };
        // A permission, terminal, filesystem or unscoped client request might
        // belong to this turn. Exclude it even if a tool event never follows.
        if id.is_none()
            || message["method"] != "session/update"
            || message.get("id").is_some()
            || !turn.dispatched
            || !core
                .pending
                .lock()
                .unwrap()
                .contains_key(&turn.request.to_string())
            || !capture.accept(&params["update"])
        {
            turn.capture = None;
        }
    }
}

fn route(reply: &Value) -> Option<&str> {
    reply["route"].as_str().filter(|id| {
        id.len() == 36
            && id.bytes().enumerate().all(|(i, b)| match i {
                8 | 13 | 18 | 23 => b == b'-',
                _ => b.is_ascii_hexdigit(),
            })
    })
}

fn checked_answer(answer: &str, job: &Job<'_>) -> Option<Value> {
    if !valid(answer, 2000) {
        return None;
    }
    let data: Value = serde_json::from_str(answer).ok()?;
    let fields = data.as_object()?;
    let allowed = match job.name {
        "intent" => matches!(
            data["intent"].as_str(),
            Some("billing" | "technical" | "account" | "shipping" | "refund" | "other")
        ),
        "priority" => matches!(
            data["priority"].as_str(),
            Some("low" | "normal" | "high" | "urgent")
        ),
        "refund" => matches!(
            data["recommendation"].as_str(),
            Some("review" | "request_details" | "ineligible")
        ),
        "extract" => {
            let copied = |s: &str| valid(s, 48) && job.prompt.contains(s);
            let grounded = |v: &Value| v.is_null() || v.as_str().is_some_and(copied);
            fields.get("orderId").is_some_and(grounded)
                && fields.get("ticketId").is_some_and(grounded)
        }
        _ => false,
    };
    let expected = if job.name == "extract" { 2 } else { 1 };
    (allowed && fields.len() == expected).then_some(data)
}

fn local_answer(reply: &Value, job: &Job<'_>) -> Option<String> {
    let route = route(reply)?;
    let data = checked_answer(reply["answer"].as_str()?, job)?;
    let note = if job.name == "refund" {
        " · advisory only, no refund issued"
    } else {
        ""
    };
    Some(format!(
        "Local model · {}{note} · outside Copilot history · {route}\n{data}",
        job.name
    ))
}

impl CopilotRuntime {
    // Already on Tauri's blocking worker. Reserve the turn before HTTP and
    // verify its ownership again before displaying an answer or enqueuing ACP.
    pub(super) fn learning_prompt(
        &self,
        session_id: &str,
        recipient: &str,
        job: Job<'_>,
    ) -> Result<CopilotPromptResult, Problem> {
        let stale = || Problem::plain("Local job cancelled or Copilot session changed.");
        let config = CONFIG.get().ok_or_else(stale)?;
        let reservation = self.core.next_request_id.fetch_add(1, Ordering::SeqCst);
        let mut payload = {
            let mut sessions = self.core.sessions.lock().unwrap();
            let session = sessions.get_mut(session_id).ok_or_else(stale)?;
            // Some("") identifies a fresh default. None is an unknown restored
            // session or a failed agent switch and cannot be attributed safely.
            let agent = session.agent.as_deref().ok_or_else(stale)?;
            if session.turn.is_some()
                || session.changing_agent.is_some()
                || agent != recipient
                || self.core.closed.load(Ordering::SeqCst)
            {
                return Err(stale());
            }
            let payload = job.payload(&config.scope, &session.cwd, agent);
            session.turn = Some(ActiveTurn {
                request: reservation,
                ticket: None,
                recipient: Some(recipient.into()),
                selection: None,
                dispatched: false,
                predicting: true,
                capture: None,
            });
            payload
        };

        let lease = Lease::begin();
        let reply = lease
            .as_ref()
            .and_then(|lease| post(&lease.client, "predict", &payload))
            .unwrap_or(Value::Null);
        let call = {
            let mut sessions = self.core.sessions.lock().unwrap();
            let session = sessions.get_mut(session_id).ok_or_else(stale)?;
            if !session
                .turn
                .as_ref()
                .is_some_and(|t| t.request == reservation && t.predicting)
            {
                return Err(stale());
            }
            let mut turn = session.turn.take().ok_or_else(stale)?;
            if session.changing_agent.is_some()
                || session.agent.as_deref() != Some(recipient)
                || self.core.closed.load(Ordering::SeqCst)
            {
                return Err(stale());
            }
            if let Some(answer) = local_answer(&reply, &job) {
                return Ok(CopilotPromptResult {
                    stop_reason: "end_turn".into(),
                    local_answer: Some(answer),
                });
            }
            let text = reply["teacherPrompt"]
                .as_str()
                .filter(|s| valid(s, 8000))
                .unwrap_or(job.prompt);
            let call = self.core.begin_request(
                "session/prompt",
                json!({"sessionId":session_id,"prompt":[{"type":"text","text":text}]}),
                ReplyEffect::None,
            )?;
            turn.request = call.id;
            turn.predicting = false;
            let miss = reply.get("answer") == Some(&Value::Null);
            if let Some(id) = route(&reply).filter(|_| miss) {
                payload["route"] = json!(id);
                turn.capture = Some(Capture::default());
            }
            session.turn = Some(turn);
            call
        };
        let lesson = lease.as_ref().map(|lease| (lease, payload));
        self.finish_prompt(session_id, call, lesson)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "fbc6a981-6e6f-4a17-9484-115cd8eec59a";

    #[test]
    fn only_explicit_supported_jobs_with_bounded_inputs_enter_the_router() {
        for name in ["intent", "priority", "extract", "refund"] {
            let tagged = format!("[[local:{name}]]   order A1");
            let job = Job::parse(&tagged).unwrap();
            assert_eq!(job.name, name);
            assert_eq!(job.prompt, "order A1");
        }
        for text in [
            "order A1",
            "example [[local:intent]] hello",
            "[[local:run]] hello",
            "[[local:refund]] ",
            "[[local:intent]] x\0",
        ] {
            assert!(Job::parse(text).is_none());
        }
        assert!(Job::parse(&format!("[[local:extract]] {}", "🚚".repeat(4000))).is_some());
        assert!(Job::parse(&format!("[[local:extract]] {}", "🚚".repeat(4001))).is_none());
    }

    #[test]
    fn scope_is_stable_and_separates_users_workspaces_and_agents() {
        let job = Job::parse("[[local:intent]] shipment").unwrap();
        let request = job.payload("user-a", "/private/one", "");
        assert_eq!(request["agent"], "default");
        assert_eq!(request["scope"].as_str().unwrap().len(), 64);
        assert!(!request.to_string().contains("/private"));
        assert_eq!(request, job.payload("user-a", "/private/one", ""));
        for (user, cwd, agent) in [
            ("user-b", "/private/one", ""),
            ("user-a", "/private/two", ""),
            ("user-a", "/private/one", "default"),
        ] {
            assert_ne!(request["scope"], job.payload(user, cwd, agent)["scope"]);
        }
    }

    #[test]
    fn collect_only_assistant_text_and_reject_tool_and_nontext_turns() {
        let mut capture = Capture::default();
        let text = |chunk: &str| {
            json!({"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":chunk}})
        };
        assert!(capture.accept(&text("one")));
        assert!(capture.accept(&json!({"sessionUpdate":"agent_thought_chunk","text":"private"})));
        assert!(capture.accept(&text(" two")));
        assert_eq!(capture.text, "one two");
        for kind in ["tool_call", "tool_call_update", "config_option_update", "error"] {
            assert!(!capture.accept(&json!({"sessionUpdate":kind})));
        }
        assert!(!capture.accept(&json!({
            "sessionUpdate":"agent_message_chunk",
            "content":{"type":"image"}
        })));
        assert!(!capture.accept(&text(&"x".repeat(2000))));
    }

    #[test]
    fn refund_advice_requires_a_route_and_cannot_authorize_an_action() {
        let job = Job::parse("[[local:refund]] shipment delayed").unwrap();
        let answer = json!({"recommendation":"review"}).to_string();
        let reply = json!({"route":ID, "answer":answer});
        let display = local_answer(&reply, &job).unwrap();
        assert!(display.contains(ID) && display.contains("advisory only"));
        assert!(local_answer(&json!({"answer":answer}), &job).is_none());
        assert!(local_answer(&json!({"route":ID,"answer":null}), &job).is_none());
        for value in [
            json!({"recommendation":"issue"}),
            json!({"recommendation":"review","action":"approve"}),
            json!({"intent":"refund"}),
        ] {
            assert!(local_answer(&json!({"route":ID,"answer":value.to_string()}), &job).is_none());
        }
    }
}
