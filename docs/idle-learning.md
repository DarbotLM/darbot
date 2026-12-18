# Per-agent idle learning

Darbot can learn repeatable, standalone support tasks from its configured teacher. A teacher is the existing built-in, remote AG-UI, Mastra or native Copilot agent. No separate cloud key is required by the learner. New agents participate through runtime discovery. Artwork and catalog entries alone never create data or models.

The service ships disabled. Enabling it allows **explicitly tagged** text to be sent to a trusted local process and stored on disk. Use approved, nonsensitive content. Verify that your provider terms and organizational policy permit training on outputs. Use a dedicated private account on a trusted machine.

## Start a local session

Run from the checkout root with Python 3.11 or later. The CPU backend uses the standard library. For Qwen, use a dedicated Python environment and a local, trusted Qwen2.5-1.5B-Instruct Hugging Face snapshot with tokenizer, chat template and safetensors. Keep it immutable and outside Git. Install the appropriate PyTorch build for the device first.

```powershell
python -m venv .venv-learning
.\.venv-learning\Scripts\Activate.ps1
python -m pip install -r idle_learning/requirements-qwen.txt
python -m unittest discover -s idle_learning/tests -v
```

Generate a session token in PowerShell. Set a stable scope unique to the deployment and desktop user. Start one learner, then launch the **rebuilt** desktop executable or the host API from this same environment so they share the token. Avoid setting it globally. Use a different scope and restart when switching accounts or repurposing a desktop agent.

```powershell
$env:DARBOT_LEARNING_TOKEN = python -c "import secrets; print(secrets.token_hex(32))"
$env:DARBOT_LEARNING_SCOPE = "lab-$env:USERNAME-v1"
$python = (Get-Command python).Source
$school = Start-Process -FilePath $python -ArgumentList '-m idle_learning serve --base "D:\Models\Qwen2.5-1.5B-Instruct"' -PassThru
```

For a CPU-only trial, replace the last line with the following command. CPU and Qwen keep separate datasets and versions. Choose the backend before collecting examples.

```powershell
$school = Start-Process -FilePath $python -ArgumentList '-m idle_learning serve' -PassThru
```

Confirm that the service binds successfully. For the existing host development stack, start the API with `bun run --cwd server dev` after the normal development prerequisites. The native desktop reads the two variables once at process startup and removes them from its child environment. Configure a separately running API independently. Use one listener per machine or network namespace. A container's loopback does not reach the host. Running the service inside an API pod requires a shared network namespace and private persistent storage.

The endpoint is fixed at `127.0.0.1:8765` with a bearer token. Keep the listener local and start it before any clients. It assumes a trusted loopback host. Do not expose it through a reverse proxy. Restart clients without the variables to disable the integration. Stop the learner with Ctrl+C in its console.

## Give any eligible agent a job

Start a fresh chat. Send one of these examples as plain text without a skill or attachment. The prefix selects the job. The text after it is the complete input.

| Prompt | Accepted response |
| --- | --- |
| `[[local:intent]] I was billed twice for my subscription.` | One `intent` from billing, technical, account, shipping, refund or other |
| `[[local:priority]] Checkout is down for every store.` | One `priority` from low, normal, high or urgent |
| `[[local:extract]] Order AB-125 belongs to ticket TK-92.` | Both `orderId` and `ticketId`, each copied exactly or null |
| `[[local:refund]] The customer has no receipt. What evidence is missing?` | One `recommendation` from review, request_details or ineligible |

Every output is a JSON object. The service checks exact fields, rejects duplicate keys, validates enums and checks extracted IDs against the message. Refund results are advisory only. Local predictions cannot invoke tools, approve payments or perform actions. The existing teacher retains its normal permissions and receives instructions to answer in JSON without using tools. A teacher reply involving tools is excluded.

The server accepts a single plain user message without resume, additional context or handoff state. For native Copilot, a tagged text job addresses the current verified agent and workspace. Teacher misses enter the normal ACP session and may see its history. Use a fresh session for independent examples. Native local replies are marked in the UI and stay outside Copilot history. The server emits `darbot.local_model` metadata on local replies. Ordinary turns and headless activity signal busy time without sending content. Controls, attachments, fleet prompts and scheduled work cannot opt themselves into training.

## What earns a job

1. On a miss, the service supplies the schema and binds a route ID to that exact input, agent, job and scope. Only one matching completed teacher response can be accepted within 15 minutes. A local response cannot label itself. Input is limited to 4,000 characters and output to 2,000. Common credential, email and payment-number patterns are excluded. The filter is incomplete. Do not use it as a redaction system.
2. SQLite stores the eligible examples and route records. Server scopes include deployment, actor, agent and profile identity. Desktop scopes include deployment/user scope, workspace and negotiated agent ID. The backend and job further partition the records. Changing a Qwen snapshot changes its fingerprint.
3. A normalized prompt family is assigned permanently to training or exam by SHA-256, approximately 80/20. Changes to case, whitespace or numeric identifiers cannot move a family across the split. A family contributes at most once. Training requires 40 eligible training families and 20 fresh held-out families, with at least two distinct answers in each set. Later rounds need 10 new training families and 20 fresh exam families. Each round uses up to 512 training and 96 held-out examples. Qwen excludes oversize token sequences.
4. The watcher waits for 300 quiet seconds by default, configurable with `serve --quiet SECONDS`. Clients renew active leases every 30 seconds. Lost leases expire after 90 seconds. One child process trains at a time. Activity signals request cancellation, followed by forced process termination if necessary. Interrupted rounds start over after quiet returns.
5. The CPU backend fits multiclass logistic regression on hashed word and bigram features. Extraction classifies tokens from local context. Scores below 0.75 abstain. Qwen trains rank-8 query and value LoRA adapters for two epochs with answer-only loss and EOS. It uses local Transformers and PEFT for both training and serving. No export, hosted notebook, model upload or Ollama import is required.
6. Both versions answer the same fresh held-out questions. Exact canonical JSON agreement is the score. Abstentions and invalid answers count as misses. A candidate must match at least **90%** and fix more misses than it introduces. The first CPU baseline abstains. The first Qwen baseline uses the untouched base. If the base passes and the adapter fails to beat it, the base can earn that job. Later ties and losing rounds leave the current version unchanged.
7. Promotion switches a SQLite pointer only after the saved model reloads and passes. A previous version remains available for rollback. About 10% of eligible traffic continues to sample the teacher. A busy device, invalid response, failing model or four-second inference deadline returns work to the teacher. A cold model may warm in the background. A missing service falls back to the agent without recording an example.

## Inspect, correct and roll back

```powershell
python -m idle_learning status
python -m idle_learning rounds
python -m idle_learning routes
python -m idle_learning weekly --chart
```

Use the full bucket ID from `status`. The weekly report counts eligible routing decisions. It cannot prove the client received each answer. The chart in `~/.darbot/idle-learning/weekly.svg` shows local share and independently graded local results. An ungraded answer contributes no accuracy claim. A passing exam means agreement with the teacher, which can itself be wrong.

```powershell
python -m idle_learning grade ROUTE_ID wrong
python -m idle_learning pause BUCKET_ID
python -m idle_learning rollback BUCKET_ID
python -m idle_learning resume BUCKET_ID
```

Replace the uppercase IDs with actual values. Grade only after checking the answer against independent evidence. A wrong grade removes the originating example from future training. Existing weights are unchanged. Pause disables local answers, new records and promotion for that bucket. Rollback restores the previous version or returns to the teacher if none exists. A rollback does not undo a business action.

Use `python -m idle_learning forget BUCKET_ID` to delete a bucket's rows and referenced artifacts. Disable the client first to prevent fresh requests from recreating the bucket. Stop the service before removing the whole data directory, including any orphaned staging directories, charts and SQLite side files. No automatic expiry is configured. SQLite, adapters and reports are sensitive local data stored without application-level encryption. Protect the folder with OS permissions and disk encryption. Use `python -m idle_learning --home PATH ...` consistently for an alternate private folder outside the checkout.

## Validation and troubleshooting

```powershell
python -m unittest discover -s idle_learning/tests -v
bun test server/tests/idle-learning.test.ts
bun run typecheck
cargo test --manifest-path desktop/src-tauri/Cargo.toml copilot::learning
```

The optional Qwen test builds a tiny random local model and checks gradient updates, reload and unchanged base weights. It skips if ML dependencies are absent. Controlled unit-test vocabulary measures plumbing only. Assess agreement and independent accuracy with representative traffic before relying on a given route.

If no examples appear, check the two client variables, loopback reachability, fresh plain-text request, schema and completed response. If a round is delayed, inspect the fresh exam count, active turns and recent round outcomes. Insufficient diversity, oversized inputs and failed rounds back off for 30 minutes. `promoted_base` means the unmodified model earned the job. Compare `old_hits` and `hits` over `nexam` to see the paired result.
