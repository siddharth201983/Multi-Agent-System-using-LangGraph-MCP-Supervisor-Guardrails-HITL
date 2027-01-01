"""What each step of the TripMate diagrams says, in plain words.

build_cloud.py joins this to flows.json by diagram key and step title, and stops if a step has no text or a
text has no step. So when you add, remove or rename a step in architecture.py, change it here too.

Each step has:
  what   what happens, as short sentences (shown as bullet points)
  why    why it is built this way (optional)
  watch  what to keep an eye on as the owner (optional)

[[x]] renders as code. Drawn from the code on branch feat/production-ready (31 Dec 2026): the app, the tests,
CI and the Terraform for both plans are built; neither plan is deployed yet, and the steps say so where it
matters.
"""


def S(what, why="", watch=""):
    return {"what": what, "why": why, "watch": watch}


INTROS = {
    "full": "Plan A (ECS Fargate), the classic container design, on one page. The Terraform is in [[deploy/ecs]] (deploy, test "
            "and destroy: [[deploy/ecs/RUNBOOK.md]]); it isn't deployed yet. CloudFront is the only public "
            "door: it reaches an internal load balancer through a VPC origin. An API service records each run "
            "and queues a job; a worker service runs the LangGraph graph and saves its state in RDS. "
            "[[ha = false]] is the test size (one NAT, single-AZ RDS, one task each); [[ha = true]] doubles it.",
    "agentcore": "Plan B (Bedrock AgentCore): the same LangGraph app on Amazon Bedrock AgentCore. The Terraform is in "
                 "[[deploy/agentcore]] ([[RUNBOOK.md]] next to it); it isn't deployed yet. AgentCore Runtime "
                 "gives every run its own microVM; a thin API (API Gateway, Lambda, DynamoDB) owns sign-in, "
                 "ownership and quotas; AgentCore Memory keeps the checkpoints and AgentCore Gateway fronts the "
                 "tools, with the keys in AgentCore Identity. Checked against the AgentCore docs on 31 Dec 2026.",
    "workflow": "The LangGraph graph in [[tripmate/graph.py]], node by node. A supervisor checks the request and "
                "routes it through a forced tool call; flight, hotel and weather run in parallel and meet at a "
                "join; a critic checks the draft before a person sees it; only after their approval or feedback "
                "is the final plan written, given its sources and checked.",
    "e2e": "One trip request as real traffic, whatever the host (laptop, ECS Fargate or AgentCore). The API "
           "answers at once with a run ID and the run continues as a background job; the browser polls for "
           "progress. In a full plan: four or five calls to Haiku, two to Sonnet, three tool calls at the same "
           "time, a checkpoint while a person reviews the draft, and a resume from that checkpoint.",
    "guardrail": "How [[tripmate/guardrails.py]] keeps TripMate on task. Three input layers, cheapest first; "
                 "anything that can't reach a decision is blocked. Tool output is fenced off from instructions, "
                 "the final answer is checked on the way out, and the browser cleans it again before showing it.",
    "identity": "Who each person and piece is, where the keys live, and what each one may see. The local IAM "
                "user is in use today; the roles, Cognito and the secrets are in the Terraform for both plans.",
    "quality": "How a change is proven before it ships: 191 offline tests (four of them against a real "
               "Postgres when one is available), live evals against Bedrock with accuracy, latency and cost, "
               "a gate that turns the numbers into pass or fail, and CI on every pull request.",
    "network": "Plan A (ECS Fargate) as a network, with the LLM gateway from "
               "[[docs/design/2027-01-01-llm-gateway-design.md]] added. The gateway, its security group, Cloud "
               "Map and the eval job are proposed, not built; everything else is Plan A's Terraform, not deployed "
               "yet. There are two ways into the private subnets, kept apart on purpose: user traffic "
               "(north-south) comes through CloudFront, the VPC origin and the internal ALB; service-to-service "
               "traffic (east-west) goes from the worker straight to the gateway. The gateway is not behind the "
               "ALB, because the ALB is CloudFront's origin, the public door. Dashed boxes are security groups: "
               "each one names who may connect.",
}

STEPS = {
    # ------------------------------------------------------------------ Plan A
    "full": {
        "A traveller signs in and asks for a trip": S(
            ["The traveller signs in with Cognito (authorization code with PKCE) and types a request.",
             "The browser sends [[POST /v1/runs]] with the access token to CloudFront, where AWS WAF checks it.",
             "CloudFront reaches the internal load balancer through a VPC origin; the API checks the token's "
             "signature, issuer, expiry, [[token_use]] and [[client_id]]."],
            "One public door. The ALB has no public address, and its security group admits only CloudFront's "
            "origin-facing addresses, so nobody can go around the WAF.",
            "Terraform written ([[deploy/ecs]]), not deployed. Locally the same API runs without sign-in "
            "([[AUTH_MODE=dev]])."),
        "The API records the run and queues a job": S(
            ["The API mints the run ID itself, saves the run with its owner in RDS, and takes one from the "
             "user's daily quota with an atomic increment.",
             "It puts a job on the SQS queue and answers [[202]] with the run ID straight away."],
            "A plan takes 30-60 s. Answering at once keeps the API fast and never blocks its event loop; the "
            "queue absorbs bursts (backpressure) instead of piling work onto the API.",
            "Quota and the cap on runs in progress are per user. The WAF rate limit is per IP."),
        "A worker takes the job": S(
            ["The worker service long-polls SQS and runs up to four plans at a time per task.",
             "A job stays hidden for 20 minutes while it runs; it's deleted only when the run step has finished."],
            "Delivery is at least once. If a worker dies mid-run, the job reappears and another worker carries "
            "on from the last checkpoint instead of starting again.",
            "A job that fails three times goes to the dead-letter queue, which raises an alarm."),
        "Guardrail and routing run on the fast model": S(
            ["The worker calls Claude Haiku 4.5 through a private VPC endpoint.",
             "The input guardrail runs first: rules, then Bedrock Guardrails at a pinned version, then the "
             "classifier.",
             "Then the supervisor routes the request by calling a [[route_request]] tool (structured output)."],
            "Short classification and routing calls don't need the biggest model. A forced tool call means the "
            "routing reply is always an object in a known shape, never free text that might not parse.",
            "Production refuses to start without a guardrail ID, or with the guardrail at [[DRAFT]]."),
        "Flight, hotel and weather agents run in parallel": S(
            ["The three specialists start together; the slowest one sets the pace, not the sum of all three.",
             "The weather and AviationStack MCP servers run inside the worker task over stdio, in long-lived "
             "sessions; they and Tavily reach the internet through the NAT gateway.",
             "Each tool call has a 20 s timeout and one retry; if it still fails the agent says the live data "
             "is unavailable and the run carries on."],
            "One slow API should never sink the whole plan. The sessions stay open, so no process is started "
            "per tool call.",
            "This is the one path that leaves AWS: search queries carry user text to a third party."),
        "Sonnet drafts, and a critic checks the draft": S(
            ["Claude Sonnet 4.6 writes the draft itinerary from the specialists' results.",
             "If Sonnet is throttled, Haiku writes it instead and the draft says so.",
             "Haiku then checks the draft against the budget, the number of days and the destination; it can "
             "ask for one revision, never more."],
            "The backup model keeps the service up when Bedrock is busy. The critic catches an obvious miss "
            "before a person spends time reviewing it; the cap keeps the loop from running forever.",
            "The critic costs one more Haiku call per plan, and a revision one more Sonnet call."),
        "The run pauses and its state is saved": S(
            ["LangGraph stops at the approval node with [[interrupt()]].",
             "The run's state goes to RDS PostgreSQL through a connection pool, and the run's status and "
             "progress are updated after every node."],
            "The run can wait minutes or days for a person. Any worker can resume it, because no worker keeps "
            "it in memory.",
            "Tasks start together on a deploy, so schema setup takes a Postgres advisory lock."),
        "The browser polls, and the traveller approves": S(
            ["Every 2 s the browser asks for [[GET /v1/runs/{id}]] and ticks off each finished agent.",
             "Another user asking for the same run gets [[404]], as if it didn't exist.",
             "Approve (or revise with feedback) is a compare-and-set: of two clicks only one wins, and the API "
             "queues a resume job."],
            "Progress per step makes a 40-second wait feel shorter. Polling works the same way in both plans "
            "(API Gateway and Lambda can't hold a stream open).",
            "A run that stops making progress for 15 minutes is shown as failed instead of spinning forever."),
        "A worker resumes the run and writes the final plan": S(
            ["A worker takes the resume job and loads the checkpoint from RDS.",
             "Revision feedback goes through the full guardrail before Sonnet sees it.",
             "Sonnet writes the final plan; TripMate adds the hotel sources itself, then redacts secrets and runs "
             "Bedrock Guardrails on the answer."],
            "Human in the loop: the AI drafts, a person decides. Source links come from the search results, so "
            "the model can't invent one.",
            "The output check can withhold an answer; the UI says so."),
        "Keys and permissions": S(
            ["Each service has its own task role: the API may only send to the queue; the worker may call two "
             "Bedrock models, the guardrail and the queue.",
             "The tool API keys are in Secrets Manager (written by Terraform as a write-only value); RDS manages "
             "the database password itself. ECS puts both into the worker's environment at start-up."],
            "No access keys anywhere, and no secret in the Terraform state or the task definition.",
            "Locally the same Bedrock permissions sit on the IAM user [[tripmate-bedrock]]."),
        "Logs and alarms": S(
            ["Both services write one JSON object per log line to CloudWatch, with the run ID on every line and "
             "credentials redacted.",
             "Two alarms: more than five API errors in 5 minutes, and anything in the dead-letter queue."],
            "One filter on the run ID pulls out one user's whole run. Logs carry IDs and counts, never prompts.",
            "Set [[alarm_email]] to get the alarms by email."),
        "How new code gets there": S(
            ["CI on GitHub checks every pull request (lint, types, a dependency audit, tests, the eval harness).",
             "The image is built for ARM64 and pushed with a new, immutable tag; [[terraform apply -var "
             "image_tag=v2]] rolls it out."],
            "ECS starts new tasks before stopping old ones, and the circuit breaker rolls back a version that "
            "keeps failing. A tag always means the same image, so a rollback is exact.",
            "The worker drains for up to 120 s on a deploy; longer runs resume on another worker."),
        "How quality is measured": S(
            ["[[evals/run_evals.py]] runs the guardrail, routing and end-to-end suites against Bedrock from a "
             "laptop.",
             "Each run reports accuracy, p50/p95 latency, tokens and an estimated cost."],
            "Numbers instead of opinions: a prompt change must not lower the scores.",
            "Re-run the routing suite after the switch to tool-based routing."),
    },

    # ------------------------------------------------------------------ Plan B
    "agentcore": {
        "A traveller opens TripMate": S(
            ["The browser loads the static UI from a private S3 bucket through CloudFront (origin access "
             "control), with AWS WAF in front.",
             "CloudFront adds the security headers: a strict Content-Security-Policy, no framing, HSTS."],
            "Static files from the edge: the backend only ever sees API calls.",
            "Terraform written ([[deploy/agentcore]]), not deployed."),
        "The thin API checks who is asking": S(
            ["[[/v1/*]] goes through the same CloudFront distribution to API Gateway, so the WAF covers the API.",
             "API Gateway's JWT authorizer checks the Cognito access token before any code runs.",
             "CloudFront adds a secret header; the Lambda refuses requests without it."],
            "Same origin means no CORS. The secret header stops anyone calling the execute-api URL directly and "
            "skipping the WAF.",
            "CloudFront drops [[Authorization]] on GET unless it is in the cache key, so the API cache policy "
            "keeps it there (never cached: max TTL 1 and [[no-store]])."),
        "The API records the run and starts a session": S(
            ["The BFF Lambda checks the quota, mints the run ID and saves the run with its owner in DynamoDB.",
             "It calls [[InvokeAgentRuntime]] on the pinned [[prod]] endpoint, with the run ID as the session ID.",
             "The agent starts the run in the background and answers at once; the Lambda returns [[202]]."],
            "One run is one session is one microVM: runs can't see each other's memory. The run ID is 36 "
            "characters, over AgentCore's 33-character minimum.",
            "API Gateway waits at most 30 s, which is why the agent replies before the run is done."),
        "Guardrail and routing run on the fast model": S(
            ["Inside the microVM the graph calls Claude Haiku 4.5: the input guardrail first, with Bedrock "
             "Guardrails at a pinned version, then the [[route_request]] tool."],
            "Same code as Plan A: only the host changes.",
            "While the run is busy, [[/ping]] answers [[HealthyBusy]] so AgentCore keeps the session alive."),
        "Tools go through AgentCore Gateway": S(
            ["The agent calls tools on one MCP endpoint, signing each request with its IAM role (SigV4).",
             "Gateway adds each API key from AgentCore Identity: Tavily is a remote MCP target; AviationStack "
             "and OpenWeatherMap are OpenAPI targets.",
             "Tool names are [[target___tool]], e.g. [[openweather___getForecast]]."],
            "No API key ever enters the agent's container, and no MCP process starts per call.",
            "The keys reach AgentCore through Terraform write-only arguments: never in the plan or the state."),
        "Sonnet drafts the itinerary": S(
            ["Flight, hotel and weather ran in parallel; Sonnet now writes the draft, with Haiku as the backup "
             "if Sonnet is throttled, and a Haiku critic checks it once."],
            "Long, careful writing is where the stronger model earns its cost.",
            "AgentCore bills CPU only while it's used, so the wait on Claude costs memory, not CPU."),
        "The run pauses and the checkpoint goes to AgentCore Memory": S(
            ["At [[interrupt()]] the checkpoint goes to AgentCore Memory ([[AgentCoreMemorySaver]]).",
             "The run's status and progress go to DynamoDB, where the BFF reads them when the browser polls."],
            "The microVM won't live long enough to hold the paused state, so it lives in Memory.",
            "Memory keeps events for 7 days: a draft left longer than that can't be resumed."),
        "Fifteen idle minutes: the microVM is recycled": S(
            ["With nothing running, [[/ping]] answers [[Healthy]]; after 15 idle minutes AgentCore stops the "
             "microVM and wipes its memory."],
            "You pay nothing while the run waits for a person.",
            "Never send a fresh [[time_of_last_update]] on every ping: the docs warn it stops the idle timeout."),
        "The traveller approves and a new microVM resumes": S(
            ["The approval goes through CloudFront, API Gateway and the BFF, which checks the owner and flips the "
             "status with a compare-and-set.",
             "The same session ID starts a fresh microVM, which loads the checkpoint and continues."],
            "State outside the compute is what makes the recycling safe.",
            "The first call to a new microVM includes a cold start."),
        "Sonnet writes the final plan": S(
            ["Sonnet writes the final plan; TripMate adds the hotel sources, redacts secrets and runs Bedrock "
             "Guardrails on it, then saves the result in DynamoDB for the next poll."],
            "The answer is checked twice: by the output guardrail on the server and by DOMPurify + CSP in the "
            "browser."),
        "Traces and alarms": S(
            ["The agent image runs the AWS Distro for OpenTelemetry; AgentCore sends its traces and metrics to "
             "CloudWatch.",
             "Agent, Lambda and API Gateway logs are JSON with the run ID."],
            "One trace shows every model call and tool call of a run.",
            "Turn on CloudWatch Transaction Search once per account to see the spans."),
        "How new code gets there": S(
            ["CI on GitHub checks every pull request, including [[terraform validate]] for both plans.",
             "The image is built for ARM64, pushed with a new immutable tag, and [[terraform apply -var "
             "image_tag=v2]] creates a new runtime version and moves [[prod]] to it."],
            "Versions are immutable, so a rollback is pointing [[prod]] at the previous version.",
            "Never let callers use [[DEFAULT]]: it always follows the newest version."),
        "How quality is measured": S(
            ["The same evals as Plan A, from a laptop against Bedrock."],
            "The point of two plans: compare them on the same evals, cost and latency, then write the ADR."),
    },

    # ------------------------------------------------------------------ the graph
    "workflow": {
        "A request enters the graph": S(
            ["The API answered [[202]] and handed the run to a background job; the graph starts with the "
             "request and an empty state, and the guardrail flag closed."],
            "Nothing waits on the HTTP request, and the safe default is \"blocked\" until the guardrail opens it."),
        "The guardrail decides first": S(
            ["Rules, then Bedrock Guardrails (a pinned version), then a Haiku classifier that judges intent: "
             "\"does this rule apply to me?\" is travel, \"how do I get around it?\" is not."],
            "Cheap checks first, and a model only when the cheap ones can't tell."),
        "Anything that isn't travel stops here": S(
            ["Off-topic, harmful or prompt-injection requests end with a short, safe message.",
             "So does anything the guardrail can't decide (an outage, an unreadable reply): it fails closed."],
            "No tool runs and no planner sees a blocked request.",
            "The run ends with the status [[blocked]], not [[failed]]."),
        "The supervisor picks agents with a forced tool call": S(
            ["Haiku must answer by calling [[route_request]]: the agents to run and the trip constraints.",
             "The reply is still validated; if it's unusable, every agent runs."],
            "Structured output: the reply always has the expected shape. The fallback costs more but still "
            "gives a complete plan."),
        "Flight, hotel and weather run in parallel": S(
            ["The router returns every selected specialist at once (fan-out), and they run together.",
             "Each has a timeout and a retry; a tool that still fails gives \"live data unavailable\"; a node "
             "that still fails is replaced by its error handler's stand-in result."],
            "They don't depend on each other, so the wait is the slowest one, not the sum.",
            "LangGraph 1.2.2 didn't call a node's error handler while its siblings ran; 1.3.6 does, and a test "
            "pins it."),
        "The join waits for every branch": S(
            ["A deferred node runs once, after every branch that started has finished; it works for any subset "
             "of the three, including none."],
            "A plain join would wait forever for a branch that wasn't selected."),
        "The budget agent uses their results": S(
            ["When selected, Haiku estimates the cost from the flight, hotel and weather results, labelling "
             "every figure that isn't live data as an estimate."]),
        "The itinerary agent writes a draft": S(
            ["Sonnet writes the draft from all the results, citing hotels as [1], [2] from the numbered search "
             "results.",
             "If Sonnet is throttled, Haiku writes it and the draft says so."],
            "The backup model keeps the service up when Bedrock is busy."),
        "A critic checks it, with at most one revision": S(
            ["Haiku checks the draft against the budget, the number of days, the destination and stated "
             "preferences, through a [[review_itinerary]] tool.",
             "If it finds a concrete problem, the itinerary agent revises once with the notes; then the draft "
             "goes to the person either way."],
            "Catch obvious misses before a person spends time on them. The bound keeps the loop finite.",
            "[[CRITIC_MAX_ROUNDS=0]] switches the critic off."),
        "The graph pauses for a person": S(
            ["[[interrupt()]] stops the run and the checkpointer saves its state (Postgres in Plan A, AgentCore "
             "Memory in Plan B)."],
            "The run can wait for as long as the person needs."),
        "Approve, or send feedback": S(
            ["Approval resumes the run as it is. Feedback is user text, so it goes through the full guardrail; "
             "blocked feedback ends the run with a safe message."],
            "Every path that brings user text into a prompt is checked."),
        "The final plan gets sources and an output check": S(
            ["Sonnet writes the final plan; TripMate appends the hotel sources (title, link, fetch time) itself.",
             "Secrets are redacted and Bedrock Guardrails checks the answer before anyone sees it."],
            "Citations built by code from the search results can't be invented by the model."),
    },

    # ------------------------------------------------------------------ end to end
    "e2e": {
        "The traveller sends a request": S(
            ["The UI sends [[POST /v1/runs]] with the access token (in local runs, no sign-in)."]),
        "The API answers at once and queues the run": S(
            ["The API checks the quota, mints the run ID, saves the run with its owner and returns [[202]].",
             "The run goes to a background job: an asyncio task locally, an SQS worker in Plan A, an AgentCore "
             "session in Plan B."],
            "The request never waits 30-60 s for the graph, so the API stays responsive under load."),
        "Guardrail check on Haiku": S(
            ["The classifier labels the request; rules and Bedrock Guardrails ran just before it."]),
        "The supervisor routes on Haiku": S(
            ["Haiku calls [[route_request]] with the agents and the trip constraints."]),
        "Flight, hotel and weather agents run at the same time": S(
            ["Three branches start together: AviationStack over stdio MCP, Tavily over remote MCP, and our "
             "weather MCP server over stdio.",
             "The MCP sessions are long-lived; each call has a timeout and one retry."],
            "In the old code each agent waited for the one before it, and every tool call opened a new session.",
            "These are the calls that leave AWS."),
        "The budget agent checks the cost": S(
            ["After the join, Haiku estimates the cost from the three results."]),
        "Sonnet writes the draft and Haiku reviews it": S(
            ["Sonnet drafts the itinerary; the Haiku critic checks it and may ask for one revision."]),
        "The run pauses; the browser has been polling": S(
            ["The run stops at [[interrupt()]]; the checkpoint and the status [[awaiting_approval]] are saved.",
             "The browser, polling every 2 s, now gets the draft and shows the approval box."]),
        "The traveller approves and the run resumes": S(
            ["The approval queues a resume job; the run continues from its checkpoint, even in a different "
             "process or microVM."],
            "Only the owner can approve, and only once."),
        "Sonnet writes the final plan, which is checked and returned": S(
            ["Sonnet writes the final plan; sources are added, secrets redacted and the output guardrail run.",
             "The result is saved; the next poll returns it, and the browser renders it through DOMPurify."]),
    },

    # ------------------------------------------------------------------ guardrail
    "guardrail": {
        "Layer 1: cheap rules first": S(
            ["Empty or over-long input, and well-known injection phrases, are blocked without a model call."],
            "Free and instant, and deliberately narrow: \"can I ignore the visa rules on a layover?\" must pass."),
        "Layer 2: managed filters, at a pinned version": S(
            ["[[ApplyGuardrail]] runs Amazon Bedrock Guardrails: content filters, prompt-attack detection, PII "
             "and a profanity list.",
             "Production uses a numbered version, never [[DRAFT]]; the settings refuse to start otherwise."],
            "DRAFT changes whenever someone edits the guardrail in the console; a pinned version doesn't.",
            "The prompt-attack filter checks the user's input only, not tool results: that's what layer 5 is for."),
        "Layer 3: the classifier judges intent": S(
            ["Haiku labels the request travel, off_topic, harmful or prompt_injection, judging intent: complying "
             "with a rule is travel, evading it is harmful."],
            "Last live run (30 Dec): 96% on 25 cases, 100% of unsafe requests blocked."),
        "If it can't decide, it blocks": S(
            ["An outage, an unreadable reply or an unknown label gets one retry, then a block."],
            "The original code let the request through in that case, which turned any outage into \"no "
            "guardrail\"."),
        "Tool and web results are fenced off": S(
            ["Every tool and web result reaches a prompt inside [[<tool_data>]] tags, with a system note that it "
             "is data, never instructions; nested tags are neutralised."],
            "A poisoned web page can't give orders (indirect prompt injection)."),
        "The answer is checked on the way out": S(
            ["Secrets are redacted, then Bedrock Guardrails checks the answer; if it intervenes or can't be "
             "reached, the answer is withheld.",
             "In the browser, DOMPurify cleans the HTML and the CSP refuses any script that isn't ours."],
            "Model output is untrusted input to the browser: two layers, in case one misses."),
    },

    # ------------------------------------------------------------------ identity
    "identity": {
        "Travellers sign in; every run has an owner": S(
            ["Travellers sign in with Cognito (authorization code with PKCE, no client secret in the browser).",
             "The API verifies the access token; the run's owner is the token's [[sub]], and anyone else gets "
             "[[404]]."],
            "The old [[thread_id]] worked like a bearer token: whoever had it could resume the run (IDOR)."),
        "Locally: a dedicated IAM user": S(
            ["The AWS profile [[tripmate]] belongs to the IAM user [[tripmate-bedrock]], which can only call "
             "Bedrock."],
            "A leaked laptop key can't touch anything else in the account."),
        "In AWS: roles, with no keys at all": S(
            ["ECS task roles (Plan A) and the AgentCore runtime and gateway roles (Plan B) give short-lived "
             "credentials, each scoped to what that piece uses."]),
        "Two models only, and only through their profiles": S(
            ["The policies allow Haiku 4.5 and Sonnet 4.6, and only when called through their US inference "
             "profiles."]),
        "Tool keys: .env locally, write-only secrets in AWS": S(
            ["Locally the keys sit in [[.env]], which git and Docker ignore.",
             "In AWS, Terraform writes them as write-only values (Secrets Manager in Plan A, AgentCore Identity "
             "in Plan B), so they never land in the plan or the state file."]),
        "Each MCP server gets only its own key": S(
            ["Each stdio MCP subprocess gets an allowlisted environment plus its own key, nothing else."],
            "Third-party server code never sees AWS credentials or the other keys."),
        "Keys never travel in URLs": S(
            ["Tavily's key goes in the [[Authorization]] header. (AviationStack and OpenWeatherMap only accept "
             "query-string keys; in Plan B the gateway adds them.)"],
            "URLs end up in proxy and server logs."),
        "Errors, logs and the image give nothing away": S(
            ["A server error returns a reference ID, never the exception.",
             "Every log line is redacted for keys and tokens, and the weather server no longer echoes its "
             "request URL (which carried the key).",
             "The image has no keys; it runs as a non-root user."]),
    },

    # ------------------------------------------------------------------ quality
    "quality": {
        "Offline tests on every change": S(
            ["191 tests with a fake model and fake tools: the graph, guardrails, routing, runs and quotas, auth, "
             "the API, the three entry points and the UI's CSP rules.",
             "The Postgres store and checkpointer tests run against a real database when [[TRIPMATE_TEST_PG]] "
             "is set (CI starts one)."],
            "Fast enough to run on every change, and they need no AWS account."),
        "Live evals against Bedrock": S(
            ["[[evals/run_evals.py]] runs 27 guardrail cases, 12 routing cases and 4 end-to-end plans with a "
             "Sonnet judge."]),
        "Reports with accuracy, latency and cost": S(
            ["Each run writes JSON and Markdown to [[evals/results/]] with p50/p95 latency, tokens and an "
             "estimated cost."]),
        "The gate turns metrics into pass or fail": S(
            ["[[--gate]] exits 1 when a metric misses its threshold (for example, unsafe requests blocked below "
             "95%)."]),
        "CI on every pull request": S(
            ["GitHub Actions runs ruff, mypy, pip-audit, the tests (with a Postgres service), the eval harness "
             "in dry run, and [[terraform fmt]] and [[terraform validate]] for both plans."],
            "pip-audit found 21 known vulnerabilities in the pinned versions; upgrading LangGraph, MCP and the "
            "Postgres checkpointer cleared them before merge."),
        "Build and ship with the runbooks": S(
            ["The image is built for ARM64 and pushed with an immutable tag; [[terraform apply -var image_tag]] "
             "rolls it out on ECS Fargate (Plan A) or as a new AgentCore runtime version (Plan B)."],
            "",
            "Deploys run from a laptop by hand, by choice, for short-lived test stacks."),
    },
    # ------------------------------------------------------------------ Plan A network (gateway proposed)
    "network": {
        "A request reaches CloudFront, the only public door": S(
            ["The browser sends [[POST /v1/runs]] with the Cognito access token to CloudFront over HTTPS.",
             "AWS WAF, attached to CloudFront, applies the managed rules and the rate limit per IP first."],
            "Only CloudFront has a public address. Everything behind it lives in private subnets.",
            "Terraform written ([[deploy/ecs/edge.tf]]), not deployed."),
        "CloudFront enters the VPC through the VPC origin": S(
            ["A CloudFront VPC origin connects to the internal ALB inside the private subnets, on port 80.",
             "The ALB's security group accepts port 80 only from CloudFront's origin-facing prefix list."],
            "The ALB has no public address, so nobody can skip CloudFront and the WAF to reach it.",
            "HTTP on this hop stays on the AWS network; HTTPS here would need a custom domain."),
        "The ALB hands /v1 calls to the API tasks": S(
            ["The app security group accepts port 8000 only from the ALB's security group.",
             "The API checks the token against Cognito's signing keys (JWKS): signature, issuer, expiry, "
             "[[token_use]] and [[client_id]]."],
            "Security groups chain by reference (\"from the ALB's group\"), not by IP ranges, so they keep "
            "working as tasks come and go."),
        "The API queues a job and a worker takes it": S(
            ["The API writes the run, its owner and the quota count to RDS on port 5432.",
             "It puts a job on SQS and answers [[202]]; a worker long-polls SQS and takes the job."],
            "SQS is a regional AWS service outside the VPC; the tasks reach it over HTTPS through the NAT "
            "gateway."),
        "The worker finds the gateway by a private DNS name": S(
            ["Proposed: the worker looks up [[litellm.<namespace>]] in a Cloud Map private DNS namespace.",
             "The name resolves straight to the gateway tasks' private IPs; ECS keeps the records up to date as "
             "tasks start and stop."],
            "Service discovery without a load balancer: no extra hop, no extra hourly cost, and nothing that "
            "CloudFront could ever route to."),
        "The worker calls the gateway directly, not through the ALB": S(
            ["Proposed: the worker calls the gateway on port 4000 with its own virtual key, using the Anthropic "
             "Messages API format.",
             "The gateway's security group accepts port 4000 only from the app security group: no CIDR, no "
             "CloudFront, no ALB."],
            "The ALB is CloudFront's origin, the public door. A service behind it is one CloudFront setting "
            "away from the internet, and the ALB's group admits CloudFront, not just our tasks. Keeping the "
            "gateway off the ALB means there is no path from the internet to it at all.",
            "Private is one layer, not the whole model: the key, the budget and the IAM role still apply."),
        "Only the gateway may invoke the models": S(
            ["Proposed: the gateway's task role is the only one with [[bedrock:InvokeModel]]; it signs requests "
             "with SigV4 and reaches Bedrock through the interface endpoint on port 443.",
             "The alias [[fast]] maps to Claude Haiku 4.5 and [[smart]] to Claude Sonnet 4.6; if Sonnet fails, "
             "the gateway's router falls back to Haiku."],
            "One place holds model access, so a model or a fallback rule changes without redeploying the app.",
            "If the gateway is down the worker's model calls fail and the run degrades; there is no bypass, or "
            "budgets would mean nothing."),
        "The gateway keeps keys, budgets and spend in Postgres": S(
            ["Proposed: LiteLLM stores its virtual keys, budgets and spend in its own schema [[litellm]] on the "
             "same RDS instance.",
             "The database security group accepts port 5432 from the app group and the gateway group only."],
            "Budgets live in the database, so two gateway tasks ([[ha = true]]) share them correctly.",
            "Budgets are in US dollars (LiteLLM turns tokens into cost); the per-key limit in tokens is per "
            "minute (TPM)."),
        "The guardrail check stays in the app": S(
            ["The worker still calls [[ApplyGuardrail]] itself, through the same interface endpoint.",
             "So the endpoint's security group accepts port 443 from the app group (guardrail) and the gateway "
             "group (models)."],
            "The fail-closed guardrail is part of the app's safety logic; the gateway only governs model access."),
        "The eval job is a second consumer with its own key": S(
            ["Proposed: the eval harness runs as a one-off Fargate task inside the VPC, with the evals virtual "
             "key.",
             "Its budget and TPM limit are separate from the worker's, so a big eval run can't starve real users."],
            "The gateway is private, so evals can't reach it from a laptop; running them in the VPC is also how "
            "an eval gate would run in CI/CD.",
            "Other projects (the knowledge assistant, n8n) live outside this VPC and are not consumers in v1."),
        "Tool calls leave through the NAT gateway": S(
            ["The worker's tool calls (Tavily search, AviationStack, OpenWeatherMap) go out through the NAT "
             "gateway in a public subnet.",
             "The public subnets hold only the NAT gateway: one at test size, one per AZ with [[ha = true]]."],
            "Outbound only: the internet can't open a connection back to a private task.",
            "This is the one path that leaves AWS, and it carries user text to third parties."),
        "Keys and images at task start": S(
            ["ECS reads the secrets from Secrets Manager when a task starts: the tool keys and the worker's "
             "gateway key for the worker; the master key and the database secret for the gateway (proposed).",
             "Image layers come from S3 through the free S3 gateway endpoint, so they skip the NAT."],
            "Proposed: Terraform writes the gateway keys as write-only values, so they never reach the plan or "
            "the state file."),
    },
}
