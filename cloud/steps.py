"""What each step of the TripMate diagrams says, in plain words.

build_cloud.py joins this to flows.json by diagram key and step title, and stops if a step has no text or a
text has no step. So when you add, remove or rename a step in architecture.py, change it here too.

Each step has:
  what   what happens, as short sentences (shown as bullet points)
  why    why it is built this way (optional)
  watch  what to keep an eye on as the owner (optional)

[[x]] renders as code. Drawn from the code at main 69aa2d7 (30 Dec 2026). AWS parts other than Bedrock and
IAM are the designed deployment, not deployed yet; the steps say so where it matters.
"""


def S(what, why="", watch=""):
    return {"what": what, "why": why, "watch": watch}


INTROS = {
    "full": "Plan A, the first deployment to try, on one page. Today TripMate runs on a laptop or in Docker, and only "
            "Amazon Bedrock and the IAM identity are in AWS. Plan A is the classic container shape: a load balancer, "
            "one ECS Fargate service running the container, Bedrock reached privately, third-party APIs through a "
            "NAT gateway, and RDS holding runs that wait for approval. Plan B (next tab) is the same app on Bedrock "
            "AgentCore.",
    "agentcore": "Plan B, the second deployment to try: the same LangGraph app on Amazon Bedrock AgentCore. "
                 "AgentCore Runtime gives every user session its own microVM; a thin API (API Gateway, Lambda, "
                 "DynamoDB) owns login, ownership and quotas; AgentCore Memory keeps the checkpoints and AgentCore "
                 "Gateway fronts the tools, with the keys in AgentCore Identity. Designed, not deployed; facts "
                 "checked against the AgentCore docs on 30 Dec 2026.",
    "workflow": "The LangGraph graph in [[backend.py]], node by node. A supervisor checks the request, then picks "
                "only the specialists it needs; a draft goes to a person, and only after their approval or "
                "feedback does the final plan get written and checked.",
    "e2e": "One trip request as real traffic, whatever the host (laptop, Docker or Fargate). Each agent is its "
           "own box: four calls to Haiku and two to Sonnet in a full plan, three MCP tools in the code's fixed "
           "order (flight, hotel, weather), a checkpoint while a person reviews the draft, and a second API "
           "call that resumes the run.",
    "guardrail": "How [[guardrails.py]] keeps TripMate on task. Three input layers, cheapest first; anything that "
                 "can't reach a decision is blocked. Tool output is fenced off from instructions, and the final "
                 "answer is checked on the way out.",
    "identity": "Who TripMate is to AWS, where its keys live, and what each piece is allowed to see. The local IAM "
                "user exists today; the roles and Secrets Manager are the designed AWS version.",
    "quality": "How a change is proven before it ships: offline tests in about a second, live evals against "
               "Bedrock with accuracy, latency and cost, and a gate that turns the numbers into pass or fail. "
               "The CI and deployment parts are designed, not built yet.",
}

STEPS = {
    "full": {
        "A traveller asks for a trip": S(
            ["The traveller types a request in the web UI, for example \"5 days in Bali from Sydney under $2000\".",
             "The browser sends it over HTTPS to the Application Load Balancer, the only public entry point."],
            "One public door makes the attack surface small: everything else sits in private subnets.",
            "The ALB is designed, not deployed. Today the same request goes straight to the app on a laptop."),
        "The load balancer hands the request to the app": S(
            ["The ALB forwards [[POST /api/travel]] to a TripMate task on ECS Fargate in a private subnet.",
             "The task runs the whole app: FastAPI for the API and the LangGraph graph for the agents."],
            "Fargate runs a container without servers to manage, and a plan can take 20-60 s, which is too long "
            "for API Gateway's 30-second limit.",
            "Set the ALB idle timeout above the longest run (the default is 60 s), or long plans get cut off."),
        "Guardrail and routing run on the fast model": S(
            ["The app calls Claude Haiku 4.5 on Bedrock through a private VPC endpoint.",
             "First the guardrail classifies the request; then the supervisor picks the agents and the trip details.",
             "If Bedrock Guardrails is configured, [[ApplyGuardrail]] runs too."],
            "Short yes/no and routing calls don't need the biggest model. Haiku is faster and cheaper, and the "
            "VPC endpoint keeps prompts off the public internet.",
            "The guardrail adds about a second (p50 0.93 s in the first live eval) before any work starts."),
        "Specialist agents call their tools over MCP": S(
            ["The weather and AviationStack MCP servers run as subprocesses inside the same container, over stdio.",
             "They, and the hotel agent's Tavily search, reach the internet through the NAT gateway.",
             "Each tool's result comes back as data for the agents."],
            "MCP gives every tool the same interface. Running the two stdio servers inside the container means "
            "no extra services to deploy.",
            "This is the one path that leaves AWS. Search queries carry user text to a third party."),
        "The itinerary is drafted on the smart model": S(
            ["The app sends the specialists' results to Claude Sonnet 4.6 through the same VPC endpoint.",
             "Sonnet writes a draft itinerary, labelling anything that isn't live data as an estimate."],
            "Long, careful writing is where the stronger model earns its cost.",
            "This is the slowest call in the run; streaming would make the wait feel shorter."),
        "The run pauses and its state is saved": S(
            ["LangGraph stops at the human-approval node with [[interrupt()]].",
             "The run's whole state is saved to RDS PostgreSQL, and the draft goes back to the traveller."],
            "A person must approve before the final plan is written. Saving the state means the run can wait "
            "minutes or days.",
            "With more than one Fargate task, Postgres is required: the approval can reach a different task."),
        "The traveller approves and gets the final plan": S(
            ["The traveller approves, or sends feedback, through the ALB.",
             "The app loads the saved state from RDS and resumes the run where it stopped.",
             "Sonnet writes the final plan; it's checked for secrets and returned."],
            "Human-in-the-loop: the AI drafts, a person decides.",
            "Feedback is user text too, so it goes through the full guardrail before Sonnet sees it."),
        "Keys and permissions": S(
            ["The task role gives the app short-lived AWS credentials that allow only two Bedrock models.",
             "Secrets Manager holds the three tool API keys; ECS puts them in the environment at start-up."],
            "No access keys in code, images or environment files on servers. The role is the least privilege the "
            "app needs.",
            "Designed. Locally the same policy is attached to the IAM user [[tripmate-bedrock]]."),
        "Logs and alarms": S(
            ["The app logs go to CloudWatch Logs, including fail-closed guardrail events and server errors with "
             "their reference IDs.",
             "Alarms would watch error rates and latency."],
            "When a user reports a reference ID, the log line with that ID shows what happened.",
            "Blocked requests aren't a metric yet. Counting them per category would show an attack, or a prompt "
            "change that starts blocking real travellers."),
        "How new code gets there": S(
            ["A push or pull request on GitHub starts GitHub Actions.",
             "CI runs the tests and the eval dry-run, builds the image and pushes it to ECR.",
             "ECS pulls the new image on deploy."],
            "Every change goes through the same checks before it can run.",
            "Designed, not built. Give CI an OIDC role in AWS rather than stored access keys."),
        "How quality is measured": S(
            ["From a laptop, [[run_evals.py]] sends fixed test cases to Bedrock.",
             "It measures guardrail accuracy, routing precision and recall, and end-to-end plan quality with "
             "Sonnet as the judge."],
            "Prompt and model changes are measured with numbers before they ship.",
            "First live run: guardrail 96%, routing 12 of 12. A perfect routing score usually means the test set "
            "is too easy."),
    },

    "agentcore": {
        "A traveller opens TripMate": S(
            ["The browser loads the web UI from S3 through CloudFront, over HTTPS.",
             "AWS WAF on CloudFront drops bad bots and request floods before anything reaches the API."],
            "No always-on servers for the UI: static files come from the edge, behind one guarded front door.",
            "WAF rate rules are the first defence against denial of wallet: every plan fans out to about six "
            "model calls."),
        "The thin API checks who is asking": S(
            ["CloudFront forwards [[/api]] calls to API Gateway.",
             "API Gateway verifies the Cognito login token (JWT) and throttles before any code runs."],
            "Authentication happens before the agent is involved, so anonymous traffic never costs a model call.",
            "Throttling here also protects the agent's own quotas, such as 25 new sessions per second."),
        "The API records the run and starts a session": S(
            ["The tripmate-api Lambda checks the user's quota, mints a run ID and stores it with the owner in "
             "DynamoDB.",
             "It calls [[InvokeAgentRuntime]] with the run ID as the session ID. AgentCore wants at least 33 "
             "characters; TripMate's IDs have 37.",
             "It answers at once with the run ID, and the graph keeps working in the background."],
            "Only the server mints run IDs and records who owns them, which closes the IDOR in today's code. Only "
            "this Lambda's role may invoke the runtime.",
            "AgentCore's default quota is 25 new sessions per second; a burst above that needs a short SQS buffer "
            "or a 429."),
        "Guardrail and routing run on the fast model": S(
            ["Inside the session's microVM the unchanged LangGraph graph runs: the guardrail and the supervisor "
             "call Claude Haiku 4.5.",
             "If Bedrock Guardrails is configured, [[ApplyGuardrail]] runs too."],
            "Each session gets its own microVM, so one user's run can never see another's memory.",
            "AgentCore bills CPU only while it's active: waiting on Bedrock costs memory time, not CPU time."),
        "Tools go through AgentCore Gateway": S(
            ["The agents call their tools through one MCP endpoint on AgentCore Gateway.",
             "Tavily is a remote MCP target; AviationStack and OpenWeatherMap are OpenAPI targets that Gateway "
             "turns into MCP tools.",
             "AgentCore Identity adds each API key on the way out."],
            "No MCP subprocess is spawned per call (today's adapter does that), and no key sits in the container "
            "or reaches the model.",
            "Search queries still carry user text to third parties."),
        "Sonnet drafts the itinerary": S(
            ["The itinerary agent sends the specialists' results to Claude Sonnet 4.6.",
             "Sonnet writes the draft, labelling anything that isn't live data as an estimate."],
            "Long, careful writing is where the stronger model earns its cost.",
            "AgentCore supports response streaming and WebSockets, so the draft can stream to the UI."),
        "The run pauses and the checkpoint goes to AgentCore Memory": S(
            ["LangGraph stops at [[interrupt()]].",
             "The checkpointer, [[AgentCoreMemorySaver]] from [[langgraph-checkpoint-aws]], saves the run's state "
             "to AgentCore Memory.",
             "The run's status in DynamoDB becomes 'waiting for approval', and the UI shows the draft."],
            "The microVM's memory won't survive, so the state has to live outside it.",
            "Memory events expire after 7 to 365 days; pick the shortest retention that still covers slow approvals."),
        "Fifteen idle minutes: the microVM is recycled": S(
            ["The traveller is still reading. After 15 minutes without activity, AgentCore ends the session's "
             "microVM and sanitises its memory.",
             "The session ID stays valid; only the compute is gone."],
            "Idle sessions stop costing money, and nothing lingers in memory.",
            "Anything kept only in RAM is lost here, which is why the checkpoint step matters."),
        "The traveller approves and a new microVM resumes": S(
            ["The approval comes back through CloudFront and API Gateway to the Lambda, which checks the owner.",
             "The Lambda invokes the same session ID, and AgentCore starts a fresh microVM.",
             "The graph loads the checkpoint from AgentCore Memory and continues with [[Command(resume=...)]]."],
            "Approvals can arrive minutes or days later; durable state makes the wait free.",
            "The approval node runs again from the top on resume, so side effects belong after [[interrupt()]]."),
        "Sonnet writes the final plan": S(
            ["The final agent sends the approved draft, or the feedback, to Sonnet.",
             "The plan is checked for secrets, stored as the run's result in DynamoDB and shown to the traveller."],
            "Feedback is user text, so it passes the full guardrail before Sonnet sees it.",
            "Results in DynamoDB contain personal travel data, so give them a TTL."),
        "Traces and alarms": S(
            ["The container runs under the ADOT distro ([[opentelemetry-instrument]]), so every node and tool call "
             "becomes an OpenTelemetry span.",
             "AgentCore Observability puts traces and metrics in CloudWatch, once CloudWatch Transaction Search is "
             "enabled."],
            "Seeing where the 40 seconds go (usually Sonnet) beats guessing.",
            "Alarm on Bedrock throttling, session quotas, guardrail fail-closed spikes and spend per hour."),
        "How new code gets there": S(
            ["A push or pull request starts GitHub Actions: tests, the eval gate, then an image pushed to ECR.",
             "Each runtime update creates a new immutable version.",
             "Production traffic uses a 'prod' endpoint pinned to a tested version."],
            "Rollback is repointing the endpoint, not rebuilding anything.",
            "The DEFAULT endpoint always follows the latest version, so never serve production from it."),
        "How quality is measured": S(
            ["From a laptop, [[run_evals.py]] sends fixed test cases to Bedrock: guardrail, routing, and end to end "
             "with Sonnet as the judge.",
             "The same suite gates every new runtime version before the prod endpoint moves."],
            "Prompt, model and platform changes are judged by numbers.",
            "First live run: guardrail 96%, routing 12 of 12; the routing set needs harder cases."),
    },
    "workflow": {
        "A request enters the graph": S(
            ["[[run_travel_agent()]] starts a new run with the traveller's message and a thread ID.",
             "The run state starts with the gate closed: [[guardrail_allowed = False]]."],
            "A closed default means a bug or missing value can never open the gate by accident.",
            ""),
        "The guardrail decides first": S(
            ["The supervisor runs the input guardrail before anything else.",
             "Layer by layer: rules, optional Bedrock Guardrails, then the Haiku classifier.",
             "Only a request classified as [[travel]] continues."],
            "Nothing expensive or risky (tools, long prompts) runs until the request is known to be safe.",
            "The tutorial version let a request through when the check failed. This one blocks it."),
        "Anything that isn't travel stops here": S(
            ["Off-topic, harmful and prompt-injection requests get a fixed, safe message.",
             "So does any request the guardrail couldn't decide on.",
             "No specialist, tool or planner runs."],
            "Fixed messages don't echo the attacker's text back, and failing closed means an outage can't switch "
            "the guardrail off.",
            "Watch the false-block rate: in the first live eval, 1 of 11 real travel questions was blocked."),
        "The supervisor picks only the agents needed": S(
            ["Haiku reads the request and returns the specialists it needs plus the trip constraints: "
             "destination, origin, dates, budget.",
             "A weather question gets only the weather agent; a full trip plan gets all four.",
             "The itinerary agent always runs."],
            "Running only what's needed saves time and money on every request.",
            "If the reply can't be parsed, every agent runs: it costs more but still gives a complete plan."),
        "Specialists run in a fixed order": S(
            ["Flight, hotel, weather, then budget, skipping any that weren't selected.",
             "The budget agent goes last so it can use the others' results.",
             "Tool output enters prompts wrapped as untrusted data."],
            "A fixed order keeps the graph simple and makes the budget step possible.",
            "They run one after another. Running the first three in parallel would cut the wait."),
        "The itinerary agent writes a draft": S(
            ["Sonnet combines the specialists' results into one draft itinerary.",
             "Live facts are stated as facts; everything else is labelled as an estimate."],
            "The strongest model does the writing that the traveller actually reads.",
            ""),
        "The graph pauses for a person": S(
            ["[[interrupt()]] stops the run and returns the draft to the traveller.",
             "The checkpointer saves the state: in memory locally, in Postgres when deployed."],
            "A person approves before anything is final.",
            "On resume, LangGraph re-runs this node from the top, so nothing before [[interrupt()]] may have side "
            "effects."),
        "Approve, or send feedback": S(
            ["Approve: the run goes straight to the final agent.",
             "Revise: the feedback goes through the full guardrail first, with context that it's feedback on a draft.",
             "Feedback that fails the guardrail ends the run with the blocked message."],
            "Every path into a prompt gets the same gate. Short feedback like \"make it cheaper\" still passes "
            "because of the context.",
            ""),
        "The final plan is checked on the way out": S(
            ["Sonnet polishes the draft, or revises it with the feedback.",
             "The output check redacts anything that looks like a secret and, when configured, runs Bedrock "
             "Guardrails on the answer.",
             "The traveller gets the final plan in seven sections."],
            "Checking output as well as input catches anything that slipped through.",
            ""),
    },

    "e2e": {
        "The traveller sends a request": S(
            ["The web UI sends the traveller's message to [[POST /api/travel]]."],
            "", "Requests are capped at 10,000 characters; the guardrail's own limit is 2,000."),
        "The graph starts a run": S(
            ["FastAPI calls [[run_travel_agent()]], which starts a new run with a thread ID.",
             "The graph is compiled once on first use, with a memory or Postgres checkpointer."],
            "Compiling lazily means importing the app needs no database, so tests run anywhere.",
            ""),
        "Guardrail check on Haiku": S(
            ["The rules check runs first, with no model call.",
             "If it passes, Haiku classifies the request. Only travel continues."],
            "A short yes/no call doesn't need the biggest model.",
            "First live eval: p50 0.93 s, p95 1.29 s for the guardrail alone."),
        "The supervisor routes on Haiku": S(
            ["A second Haiku call picks the specialists and extracts the trip constraints.",
             "A full trip plan gets all four specialists; a weather question gets only the weather agent.",
             "Its JSON is parsed strictly; unknown agents are dropped."],
            "",
            "Routing p95 was 3.3 s in the first live eval: one slow call can dominate."),
        "The flight agent queries AviationStack": S(
            ["The flight agent runs first: the code's fixed order is flight, hotel, weather, budget.",
             "The pinned AviationStack MCP server (1.8.1) fetches airport and airline lists over HTTPS.",
             "Haiku turns them into flight guidance."],
            "Pinning means the third-party code can't change between runs.",
            "The lists aren't route-specific fares, so prices are estimates."),
        "The hotel agent searches Tavily": S(
            ["The hotel agent sends a focused query, like \"best hotels in Tokyo\", to Tavily's remote MCP server.",
             "The API key goes in an [[Authorization: Bearer]] header.",
             "No model call happens in this step."],
            "A focused query brings back more relevant results than the whole request would.",
            "Search results are untrusted: they're wrapped as data before any prompt sees them."),
        "The weather agent asks its own MCP server": S(
            ["Our weather MCP server runs as a subprocess and calls OpenWeatherMap for the current weather and "
             "forecast.",
             "The destination comes from the supervisor, so there's no extra model call."],
            "Reusing the supervisor's destination fixed a bug: the old helper never returned it.",
            ""),
        "The budget agent checks the cost": S(
            ["Haiku estimates costs by category from the other agents' results and checks them against the budget."],
            "It runs last among the specialists so it can use their results.", ""),
        "Sonnet writes the draft itinerary": S(
            ["The itinerary agent sends all the specialists' results, wrapped as untrusted data, to Sonnet.",
             "Sonnet writes the draft itinerary."],
            "The longest, most important text goes to the stronger model.",
            ""),
        "The run pauses and the draft goes back": S(
            ["The human-approval node calls [[interrupt()]]: the run stops and its state is saved in the "
             "checkpointer.",
             "The interrupt payload comes back through the first API call, so the traveller gets the draft and "
             "the thread ID ([[requires_approval: true]])."],
            "The traveller can take their time; the run waits.",
            "With the memory checkpointer, a restart loses paused runs. Use Postgres when deployed."),
        "The traveller approves and the run resumes": S(
            ["The UI calls [[POST /api/travel/approve]] with the thread ID and the decision.",
             "[[resume_travel_agent()]] loads the checkpoint, and the run continues from the approval node.",
             "Feedback instead of approval would first go through the full guardrail."],
            "",
            "With more than one server, this call can reach a different one than the first call: only Postgres "
            "makes that work."),
        "Sonnet writes the final plan, which is checked and returned": S(
            ["The final agent asks Sonnet for the final plan.",
             "The output check redacts secrets (and runs Bedrock Guardrails when configured).",
             "The checked plan goes back as the response to the approve call."],
            "", "A full run makes about five to seven model calls; the eval report shows the real number."),
    },

    "guardrail": {
        "Layer 1: cheap rules first": S(
            ["Empty or over-long requests are blocked.",
             "Well-known injection phrases (\"ignore all previous instructions\", fake role tags) are blocked.",
             "Everything else goes on to the next layer."],
            "Rules cost nothing and catch the obvious attacks before any model call.",
            "They're kept narrow on purpose: \"Can I ignore the visa rules on a layover?\" passes."),
        "Layer 2: managed filters, if configured": S(
            ["With [[BEDROCK_GUARDRAIL_ID]] set, Amazon Bedrock Guardrails checks the text.",
             "If it intervenes, the request is blocked."],
            "A managed filter adds checks (PII, content categories, prompt attacks) that AWS maintains.",
            "It's optional and off by default; the IAM policy needs its last statement to use it."),
        "Layer 3: the classifier judges intent": S(
            ["Claude Haiku labels the request: travel, off_topic, harmful or prompt_injection.",
             "Only travel passes.",
             "It judges intent: asking whether a rule applies is travel; asking how to get around it is harmful."],
            "Rules can't understand meaning; a small model can, cheaply.",
            "The first live eval blocked a real transit-visa question as harmful. The prompt now states the "
            "intent principle; rerun the eval to confirm."),
        "If it can't decide, it blocks": S(
            ["An unreadable reply or an error gets one retry.",
             "Still no answer, or the managed guardrail is unreachable: the request is blocked.",
             "A missing or unknown label never counts as allowed."],
            "Fail closed: a guardrail that lets everything through during an outage isn't a guardrail.",
            "Every one of these paths has a test."),
        "Tool and web results are fenced off": S(
            ["Text from Tavily, AviationStack and OpenWeatherMap is wrapped in [[<tool_data>]] tags.",
             "Any tag inside it is neutralised, and the system prompt says to treat it as data only."],
            "A web page can contain instructions (indirect prompt injection). Wrapping makes them data.",
            "This reduces the risk; it doesn't remove it. The specialists have read-only tools, which limits the "
            "damage."),
        "The answer is checked on the way out": S(
            ["Anything that looks like a secret (AWS keys, API keys, private keys) is replaced with [[[REDACTED]]].",
             "With Bedrock Guardrails configured, the answer is checked too.",
             "If that check intervenes or can't be reached, a safe message replaces the plan."],
            "Output checks catch what input checks miss.",
            ""),
    },

    "identity": {
        "Locally: a dedicated IAM user": S(
            ["The IAM user [[tripmate-bedrock]] is used through the AWS profile [[tripmate]].",
             "It has one inline policy, [[bedrock-invoke]], and nothing else."],
            "A separate identity per app means a leaked key can only call two models, not the whole account.",
            "If [[AWS_PROFILE]] is already set in your shell, it wins over [[.env]]: unset it first."),
        "In AWS: a task role, with no keys at all": S(
            ["On ECS the app would use a task role with the same policy.",
             "AWS hands the task short-lived credentials; there are no access keys to store or rotate."],
            "Roles are the AWS-native way to give a service access without a secret.",
            "Designed, not deployed."),
        "Two models only, and only through their profiles": S(
            ["The policy allows [[bedrock:InvokeModel]] on the Haiku 4.5 and Sonnet 4.6 inference profiles.",
             "The models behind them are allowed only when the call comes through those profiles.",
             "Any other model, or a direct call, is denied."],
            "Least privilege: the app can't use, or run up costs on, models it doesn't need.",
            "Verified 30 Dec: Haiku works through the [[tripmate]] profile. Sonnet gets checked by the e2e eval."),
        "Tool keys: .env locally, Secrets Manager in AWS": S(
            ["Locally, [[load_dotenv]] reads the Tavily, AviationStack and OpenWeatherMap keys from [[.env]].",
             "In AWS, the execution role reads them from Secrets Manager and ECS sets them as environment "
             "variables."],
            "[[.env]] is ignored by both git and Docker, so keys never end up in the repo or an image.",
            ""),
        "Each MCP server gets only its own key": S(
            ["Each MCP subprocess gets a short allowlist of variables (PATH, HOME, TLS and proxy settings) plus "
             "its own API key.",
             "Other API keys and any AWS credentials in the environment stay out."],
            "[[aviationstack-mcp]] is third-party code from PyPI; it shouldn't see keys it doesn't use.",
            "The tutorial passed the whole environment to every server."),
        "Keys never travel in URLs": S(
            ["The Tavily key goes in an [[Authorization: Bearer]] header.",
             "The tutorial put it in the URL query string."],
            "URLs end up in proxy, load balancer and server logs; headers usually don't.",
            ""),
        "Errors and the image give nothing away": S(
            ["A server error returns only a short reference ID; the details go to the server log.",
             "The Docker image contains no secrets, and the container runs as a non-root user."],
            "Exception text can reveal file paths, keys or internals to an attacker.",
            ""),
    },

    "quality": {
        "Offline tests on every change": S(
            ["63 pytest tests run with a fake model and fake MCP tools, in about a second.",
             "They cover every fail-closed path, the routing rules, the full graph (pause, resume, feedback) and "
             "secret redaction."],
            "Fast tests that need no AWS run on every change, so mistakes show up immediately.",
            ""),
        "Live evals against Bedrock": S(
            ["[[run_evals.py]] sends fixed cases to the real models: 27 guardrail, 12 routing, 4 end-to-end.",
             "End-to-end plans are scored from 1 to 5 by Sonnet as the judge."],
            "Tests prove the code works; evals measure how well the models behave.",
            "Live runs cost money: about a cent each for guardrail and routing, more for end-to-end."),
        "Reports with accuracy, latency and cost": S(
            ["Each run writes JSON and Markdown: the metrics, every miss, p50 and p95 latency, tokens and "
             "estimated cost.",
             "Reports are timestamped, so two runs can be compared."],
            "A miss list shows exactly which cases to look at after a change.",
            "Costs are estimates from list prices in [[llm.py]]."),
        "The gate turns metrics into pass or fail": S(
            ["With [[--gate]], the run exits with an error when a metric misses its threshold.",
             "For example: at least 95% of unsafe requests blocked, at most 10% of travel questions blocked."],
            "A number with a threshold can stop a bad change automatically.",
            ""),
        "CI on every pull request (designed)": S(
            ["GitHub Actions would run the tests and the eval dry-run on every pull request.",
             "A nightly job would run the live evals with [[--gate]]."],
            "Cheap checks on every change, expensive ones once a day.",
            "Designed, not built yet."),
        "Build and ship (designed)": S(
            ["After the checks pass, CI builds the Docker image and pushes it to ECR.",
             "ECS Fargate deploys the new image."],
            "",
            "Designed, not built. Use an OIDC role for CI, not stored keys."),
    },
}
