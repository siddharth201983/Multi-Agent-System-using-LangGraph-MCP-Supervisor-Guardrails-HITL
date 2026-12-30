#!/usr/bin/env python3
"""
TripMate architecture diagrams, as code (mingrammer `diagrams`).

Drawn from the code at main 69aa2d7 (30 Dec 2026). What exists today: the app (FastAPI + LangGraph),
its MCP servers, Claude on Amazon Bedrock and the least-privilege IAM identity. It runs on a laptop
or in Docker. The rest of the AWS picture is DESIGNED, labelled "(designed)", in two plans to try one
after the other: Plan A (diagram 1: load balancer, ECS Fargate, RDS, Secrets Manager, CloudWatch, ECR, CI)
and Plan B (diagram 1b: the same app on Amazon Bedrock AgentCore, checked against the AgentCore docs on
30 Dec 2026).

Each diagram is also a FLOW: edges carry step numbers, and the steps (title and the edges they light
up) are written to flows.json. What each step SAYS is in steps.py, matched by step title, so a step
added or renamed here needs its text there too. build_cloud.py turns the SVGs + flows.json + steps.py
+ details.py into the interactive TRIPMATE-ARCHITECTURE.html. Node ids are stable (nodeid=...) so the
viewer can find them.

    python cloud/architecture.py        # needs `pip install -r requirements-docs.txt` and graphviz
"""
import json
import pathlib

from diagrams import Cluster, Diagram, Edge
from diagrams.aws.compute import ECR, Fargate, Lambda
from diagrams.aws.database import Dynamodb, RDSPostgresqlInstance
from diagrams.aws.general import Users as AwsUsers
from diagrams.aws.management import CloudwatchLogs
from diagrams.aws.ml import Bedrock
from diagrams.aws.network import ALB, APIGateway, CloudFront, Endpoint, NATGateway
from diagrams.aws.security import (
    IAM,
    WAF,
    Cognito,
    IAMRole,
    IdentityAndAccessManagementIamPermissions,
    SecretsManager,
)
from diagrams.aws.storage import S3
from diagrams.onprem.ci import GithubActions
from diagrams.onprem.client import User, Users
from diagrams.onprem.database import Postgresql
from diagrams.onprem.network import Internet
from diagrams.onprem.vcs import Github
from diagrams.programming.flowchart import (
    Action,
    Decision,
    Delay,
    Document,
    Inspection,
    InputOutput,
    ManualInput,
    MultipleDocuments,
    Preparation,
    StartEnd,
)
from diagrams.programming.framework import Fastapi
from diagrams.programming.language import Python

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)

BASE_ATTR = {"fontsize": "15", "bgcolor": "white", "pad": "0.5", "splines": "spline", "nodesep": "0.6",
             "ranksep": "1.2", "fontname": "Helvetica"}
NODE_ATTR = {"fontname": "Helvetica", "fontsize": "12"}
EDGE_ATTR = {"fontname": "Helvetica", "fontsize": "11"}

GREEN = "darkgreen"   # inside AWS on a private path, or the allowed path through a check
RED = "firebrick"     # leaves AWS for the internet, a blocked path, or a risk worth knowing
REGISTRY = []


class Flow:
    """One diagram's step-through: edges labelled with step numbers, steps written to flows.json (text: steps.py)."""

    def __init__(self, key, file, title):
        self.key, self.file, self.title, self.steps = key, file, title, []
        REGISTRY.append(self)

    def step(self, title, nodes=()):
        self.steps.append({"t": title, "e": [], "n": [n if isinstance(n, str) else n.nodeid for n in nodes]})
        return len(self.steps)

    def link(self, a, b, n, label="", **attrs):
        self.steps[n - 1]["e"].append([a.nodeid, b.nodeid])
        a >> Edge(label=f"{n}  {label}" if label else str(n), **attrs) >> b


def diagram(flow, **extra):
    return Diagram(flow.title, filename=str(OUT / flow.file), show=False, direction=extra.pop("direction", "LR"),
                   outformat=["png", "svg"], graph_attr=BASE_ATTR | extra, node_attr=NODE_ATTR, edge_attr=EDGE_ATTR)


# =========================================================================== #
# 1. PLAN A: THE FULL ARCHITECTURE ON ONE PAGE (ECS Fargate, the first deployment to try).
#
# Users reach an ALB; one ECS Fargate service runs the TripMate container, with the two stdio MCP
# servers as subprocesses inside it. Bedrock is reached privately through a bedrock-runtime VPC
# endpoint; third-party APIs go out through a NAT gateway. RDS holds paused runs. Secrets Manager,
# the task role, CloudWatch and ECR around it; GitHub Actions ships the image; evals hit Bedrock.
# =========================================================================== #
f = Flow("full", "tripmate-01-full", "Plan A: TripMate on AWS with ECS Fargate, the full architecture on one page")
a_ask = f.step("A traveller asks for a trip")
a_alb = f.step("The load balancer hands the request to the app")
a_fast = f.step("Guardrail and routing run on the fast model")
a_tools = f.step("Specialist agents call their tools over MCP")
a_smart = f.step("The itinerary is drafted on the smart model")
a_pause = f.step("The run pauses and its state is saved")
a_final = f.step("The traveller approves and gets the final plan")
a_keys = f.step("Keys and permissions")
a_logs = f.step("Logs and alarms")
a_ship = f.step("How new code gets there")
a_evals = f.step("How quality is measured")
with diagram(f, ranksep="1.1"):
    users = AwsUsers("Travellers\nbrowser", nodeid="travellers")
    dev = User("Developer\nlive evals", nodeid="developer")
    with Cluster("AWS account  ·  us-east-1"):
        with Cluster("VPC  (designed)"):
            with Cluster("Public subnets"):
                alb = ALB("Application Load Balancer\nHTTPS :443", nodeid="alb")
                nat = NATGateway("NAT gateway\noutbound only", nodeid="nat")
            with Cluster("Private subnets"):
                with Cluster("ECS Fargate task  ·  TripMate container"):
                    app = Fargate("FastAPI + LangGraph\napp.py · backend.py", nodeid="app")
                    mcp_w = Python("Weather MCP server\nstdio subprocess", nodeid="mcp_weather")
                    mcp_a = Python("AviationStack MCP 1.8.1\nstdio subprocess", nodeid="mcp_aviation")
                rds = RDSPostgresqlInstance("RDS PostgreSQL\nLangGraph checkpoints", nodeid="rds")
                vpce = Endpoint("VPC endpoint\nbedrock-runtime", nodeid="vpce")
        with Cluster("Amazon Bedrock  (in use today)"):
            haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
            sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
            bguard = Bedrock("Bedrock Guardrails\noptional layer", nodeid="bedrock_guardrails")
        secrets = SecretsManager("Secrets Manager\ntool API keys", nodeid="secrets")
        role = IAMRole("ECS task role\nInvokeModel, 2 profiles", nodeid="task_role")
        logs = CloudwatchLogs("CloudWatch Logs\n+ alarms", nodeid="cloudwatch")
        ecr = ECR("ECR\ntripmate image", nodeid="ecr")
    with Cluster("Third-party APIs  (internet)"):
        tavily = Internet("Tavily MCP\nremote, HTTPS", nodeid="tavily")
        av_api = Internet("AviationStack API", nodeid="aviationstack_api")
        owm = Internet("OpenWeatherMap API", nodeid="openweather")
    with Cluster("Delivery  (designed)"):
        gh = Github("GitHub repo", nodeid="github")
        gha = GithubActions("GitHub Actions\ntests · build · push", nodeid="gha")

    f.link(users, alb, a_ask, "HTTPS", color=RED)
    f.link(alb, app, a_alb, "/api/travel", color=GREEN)
    f.link(app, vpce, a_fast, "InvokeModel", color=GREEN)
    f.link(vpce, haiku, a_fast, "guardrail · routing", color=GREEN)
    f.link(vpce, bguard, a_fast, "ApplyGuardrail", color=GREEN, style="dashed")
    f.link(app, mcp_w, a_tools, "stdio")
    f.link(app, mcp_a, a_tools, "stdio")
    f.link(app, nat, a_tools, "Tavily search")
    f.link(mcp_w, nat, a_tools, "OpenWeatherMap call")
    f.link(mcp_a, nat, a_tools, "AviationStack call")
    f.link(nat, tavily, a_tools, "HTTPS search", color=RED)
    f.link(nat, owm, a_tools, "HTTPS weather", color=RED)
    f.link(nat, av_api, a_tools, "HTTPS flights", color=RED)
    f.steps[a_smart - 1]["n"] += ["app"]
    f.link(vpce, sonnet, a_smart, "draft · final plan", color=GREEN)
    f.link(app, rds, a_pause, "checkpoint", color=GREEN)
    f.steps[a_final - 1]["n"] += ["travellers", "alb", "sonnet"]
    f.link(rds, app, a_final, "resume", color=GREEN, style="dashed")
    f.link(secrets, app, a_keys, "env at start", style="dotted")
    f.link(role, app, a_keys, "temporary credentials", style="dotted")
    f.link(app, logs, a_logs, "logs · guardrail blocks", style="dotted")
    f.link(gh, gha, a_ship, "push / PR")
    f.link(gha, ecr, a_ship, "image")
    f.link(ecr, app, a_ship, "pull on deploy", style="dashed")
    f.link(dev, haiku, a_evals, "run_evals.py", style="dashed")
    f.link(dev, sonnet, a_evals, "e2e + judge", style="dashed")


# =========================================================================== #
# 1b. PLAN B: THE SAME APP ON AMAZON BEDROCK AGENTCORE (designed; the second deployment to try).
#
# The LangGraph code doesn't change. AgentCore Runtime runs the container (POST /invocations and GET /ping
# on port 8080), one microVM per session, recycled after 15 idle minutes, so checkpoints live in AgentCore
# Memory (AgentCoreMemorySaver). A thin API (API Gateway + Lambda + DynamoDB) owns login, ownership, quotas
# and run IDs. Tools sit behind AgentCore Gateway (Tavily as a remote MCP target, AviationStack and
# OpenWeatherMap as OpenAPI targets) with the keys in AgentCore Identity. diagrams 0.25.1 has no AgentCore
# icon, so the AgentCore boxes use the Bedrock one.
# =========================================================================== #
f = Flow("agentcore", "tripmate-01b-agentcore", "Plan B: TripMate on Amazon Bedrock AgentCore (designed)")
b_open = f.step("A traveller opens TripMate")
b_auth = f.step("The thin API checks who is asking")
b_start = f.step("The API records the run and starts a session")
b_fast = f.step("Guardrail and routing run on the fast model")
b_tools = f.step("Tools go through AgentCore Gateway")
b_draft = f.step("Sonnet drafts the itinerary")
b_pause = f.step("The run pauses and the checkpoint goes to AgentCore Memory")
b_idle = f.step("Fifteen idle minutes: the microVM is recycled")
b_resume = f.step("The traveller approves and a new microVM resumes")
b_final = f.step("Sonnet writes the final plan")
b_obs = f.step("Traces and alarms")
b_ship = f.step("How new code gets there")
b_evals = f.step("How quality is measured")
with diagram(f, ranksep="1.0"):
    users = AwsUsers("Travellers\nbrowser", nodeid="travellers")
    dev = User("Developer\nlive evals", nodeid="developer")
    with Cluster("AWS account  ·  Plan B (designed)"):
        with Cluster("Edge"):
            cdn = CloudFront("CloudFront\nHTTPS: UI + /api", nodeid="ac_cloudfront")
            waf = WAF("AWS WAF\nrate rules · bad bots", nodeid="ac_waf")
            ui = S3("S3\nstatic web UI", nodeid="ac_s3")
        cog = Cognito("Cognito\nlogin (JWT)", nodeid="ac_cognito")
        with Cluster("Thin API (BFF)"):
            apigw = APIGateway("API Gateway\nJWT check · throttling", nodeid="ac_apigw")
            bff = Lambda("tripmate-api Lambda\nowner check · quota · run_id", nodeid="ac_bff")
            runs = Dynamodb("DynamoDB\nruns: owner · status · result\n+ tool cache (TTL)", nodeid="ac_runs")
        with Cluster("Amazon Bedrock AgentCore"):
            with Cluster("AgentCore Runtime  ·  TripMate LangGraph container"):
                vm1 = Bedrock("Session microVM\nthe draft run", nodeid="ac_vm_draft")
                vm2 = Bedrock("New microVM, same session\nresume after approval", nodeid="ac_vm_resume")
                ver = Document("Versions + endpoints\nprod: pinned version\nDEFAULT: latest", nodeid="ac_versions")
            mem = Bedrock("AgentCore Memory\nLangGraph checkpoints", nodeid="ac_memory")
            gw = Bedrock("AgentCore Gateway\none MCP endpoint", nodeid="ac_gateway")
            ident = Bedrock("AgentCore Identity\ntool API keys", nodeid="ac_identity")
            obs = Bedrock("AgentCore Observability\nOpenTelemetry", nodeid="ac_observability")
        with Cluster("Amazon Bedrock  (in use today)"):
            haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
            sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
            bguard = Bedrock("Bedrock Guardrails\noptional layer", nodeid="bedrock_guardrails")
        cw = CloudwatchLogs("CloudWatch\ntraces · logs · alarms", nodeid="cloudwatch")
        ecr = ECR("ECR\ntripmate image", nodeid="ac_ecr")
    with Cluster("Third-party APIs  (internet)"):
        tav = Internet("Tavily MCP\nremote MCP target", nodeid="tavily")
        av = Internet("AviationStack API\nOpenAPI target", nodeid="ac_aviationstack")
        owm = Internet("OpenWeatherMap API\nOpenAPI target", nodeid="ac_openweather")
    with Cluster("Delivery  (designed)"):
        gh = Github("GitHub repo", nodeid="github")
        gha = GithubActions("GitHub Actions\ntests · eval gate · build", nodeid="gha")

    f.link(users, cdn, b_open, "HTTPS", color=RED)
    f.link(cdn, ui, b_open, "UI files", color=GREEN)
    f.link(waf, cdn, b_open, "attached", style="dotted")
    f.link(cdn, apigw, b_auth, "/api", color=GREEN)
    f.link(apigw, cog, b_auth, "verify JWT", style="dotted")
    f.link(apigw, bff, b_start, "invoke BFF", color=GREEN)
    f.link(bff, runs, b_start, "run_id + owner", color=GREEN)
    f.link(bff, vm1, b_start, "InvokeAgentRuntime\nsession id = run_id", color=GREEN)
    f.link(vm1, haiku, b_fast, "guardrail · routing", color=GREEN)
    f.link(vm1, bguard, b_fast, "ApplyGuardrail", color=GREEN, style="dashed")
    f.link(vm1, gw, b_tools, "MCP tool calls", color=GREEN)
    f.link(gw, ident, b_tools, "API keys", style="dotted")
    f.link(gw, tav, b_tools, "HTTPS + API key", color=RED)
    f.link(gw, av, b_tools, "HTTPS + API key", color=RED)
    f.link(gw, owm, b_tools, "HTTPS + API key", color=RED)
    f.link(vm1, sonnet, b_draft, "draft", color=GREEN)
    f.link(vm1, mem, b_pause, "checkpoint at interrupt()", color=GREEN)
    f.link(vm1, runs, b_pause, "status: waiting for approval", style="dashed")
    f.link(vm1, vm2, b_idle, "15 min idle: microVM ends, memory wiped", color=RED, style="dotted")
    f.steps[b_resume - 1]["n"] += ["travellers", "ac_cloudfront", "ac_apigw"]
    f.link(bff, vm2, b_resume, "same session id", color=GREEN)
    f.link(mem, vm2, b_resume, "load checkpoint", color=GREEN, style="dashed")
    f.link(vm2, sonnet, b_final, "final plan", color=GREEN)
    f.link(vm2, runs, b_final, "result", style="dashed")
    f.steps[b_final - 1]["n"] += ["travellers"]
    f.link(vm1, obs, b_obs, "OTel traces", style="dotted")
    f.link(obs, cw, b_obs, "traces · metrics · alarms", style="dotted")
    f.link(gh, gha, b_ship, "push / PR")
    f.link(gha, ecr, b_ship, "image")
    f.link(ecr, ver, b_ship, "new immutable version")
    f.link(ver, vm1, b_ship, "prod endpoint serves sessions", style="dashed")
    f.link(dev, haiku, b_evals, "run_evals.py", style="dashed")
    f.link(dev, sonnet, b_evals, "e2e + judge", style="dashed")


# =========================================================================== #
# 2. THE AGENT WORKFLOW (the LangGraph graph in backend.py).
#
# supervisor (guardrail, then routing) -> selected specialists in fixed order -> itinerary ->
# interrupt for a human -> final agent -> output check. Feedback goes back through the guardrail.
# =========================================================================== #
f = Flow("workflow", "tripmate-02-workflow", "Agent workflow: the LangGraph graph")
w_in = f.step("A request enters the graph")
w_guard = f.step("The guardrail decides first")
w_block = f.step("Anything that isn't travel stops here")
w_route = f.step("The supervisor picks only the agents needed")
w_spec = f.step("Specialists run in a fixed order")
w_draft = f.step("The itinerary agent writes a draft")
w_pause = f.step("The graph pauses for a person")
w_review = f.step("Approve, or send feedback")
w_out = f.step("The final plan is checked on the way out")
with diagram(f, direction="TB", ranksep="0.7", nodesep="0.8", pad="1.2"):
    start = StartEnd("Trip request\n/api/travel", nodeid="wf_start")
    guard = Decision("Input guardrail\nrules · Bedrock Guardrails · classifier", nodeid="wf_guard")
    blocked = Action("Blocked\nsafe message, no tools run", nodeid="wf_blocked")
    route = Decision("Supervisor routing\nHaiku picks agents + constraints", nodeid="wf_route")
    with Cluster("Specialists  ·  only the selected ones run"):
        flight = Action("Flight agent\nAviationStack MCP + Haiku", nodeid="wf_flight")
        hotel = Action("Hotel agent\nTavily MCP, no model call", nodeid="wf_hotel")
        weather = Action("Weather agent\nweather MCP", nodeid="wf_weather")
        budget = Action("Budget agent\nHaiku", nodeid="wf_budget")
    itin = Action("Itinerary agent\nSonnet writes the draft", nodeid="wf_itinerary")
    human = ManualInput("Human approval\nLangGraph interrupt()", nodeid="wf_human")
    ckpt = Postgresql("Checkpointer\nmemory or Postgres", nodeid="wf_checkpointer")
    fb = Decision("Feedback guardrail\nrevisions only", nodeid="wf_feedback")
    final = Action("Final agent\nSonnet polishes or revises", nodeid="wf_final")
    out = Inspection("Output check\nredact secrets · Bedrock Guardrails", nodeid="wf_output")
    end = StartEnd("Final plan", nodeid="wf_end")

    f.link(start, guard, w_in)
    f.link(guard, route, w_guard, "travel", color=GREEN)
    f.link(guard, blocked, w_block, "off-topic · harmful · injection · can't decide", color=RED)
    f.link(route, flight, w_route, "selected agents, in order")
    f.link(flight, hotel, w_spec)
    f.link(hotel, weather, w_spec)
    f.link(weather, budget, w_spec)
    f.link(budget, itin, w_spec)
    f.link(itin, human, w_draft, "draft")
    f.link(human, ckpt, w_pause, "state saved", style="dotted")
    f.link(human, final, w_review, "approve", color=GREEN)
    f.link(human, fb, w_review, "revise + feedback", style="dashed")
    f.link(fb, final, w_review, "passes", color=GREEN)
    f.link(fb, blocked, w_review, "blocked", color=RED, style="dashed")
    f.link(final, out, w_out)
    f.link(out, end, w_out, color=GREEN)


# =========================================================================== #
# 3. END TO END: ONE TRIP REQUEST, FROM THE BROWSER TO THE FINAL PLAN.
#
# The real runtime path, whatever the host (laptop, Docker or ECS Fargate). Every node of the graph
# that does work is its own box, so each step has its own numbered arrow: guardrail and supervisor on
# Haiku, then the specialists in the code's fixed order (flight, hotel, weather, budget), the draft on
# Sonnet, the pause at interrupt(), and the /approve call that resumes the run for the final plan.
# =========================================================================== #
f = Flow("e2e", "tripmate-03-e2e", "End to end: one trip request, from the browser to the final plan")
e_req = f.step("The traveller sends a request")
e_graph = f.step("The graph starts a run")
e_guard = f.step("Guardrail check on Haiku")
e_route = f.step("The supervisor routes on Haiku")
e_flight = f.step("The flight agent queries AviationStack")
e_hotel = f.step("The hotel agent searches Tavily")
e_weather = f.step("The weather agent asks its own MCP server")
e_budget = f.step("The budget agent checks the cost")
e_itin = f.step("Sonnet writes the draft itinerary")
e_pause = f.step("The run pauses and the draft goes back")
e_resume = f.step("The traveller approves and the run resumes")
e_final = f.step("Sonnet writes the final plan, which is checked and returned")
with diagram(f, ranksep="0.9", nodesep="0.45"):
    trav = Users("Traveller\nweb UI", nodeid="e_traveller")
    with Cluster("TripMate app  ·  laptop, Docker or ECS Fargate"):
        api_t = Fastapi("FastAPI\nPOST /api/travel", nodeid="e_api_travel")
        api_a = Fastapi("FastAPI\nPOST /api/travel/approve", nodeid="e_api_approve")
        with Cluster("LangGraph graph  ·  backend.py"):
            g_guard = Decision("Input guardrail", nodeid="e_guard")
            g_sup = Decision("Supervisor routing", nodeid="e_supervisor")
            g_flight = Action("Flight agent", nodeid="e_flight")
            g_hotel = Action("Hotel agent", nodeid="e_hotel")
            g_weather = Action("Weather agent", nodeid="e_weather")
            g_budget = Action("Budget agent", nodeid="e_budget")
            g_itin = Action("Itinerary agent", nodeid="e_itinerary")
            g_human = ManualInput("Human approval\ninterrupt()", nodeid="e_human")
            g_final = Action("Final agent\n+ output check", nodeid="e_final")
        wserver = Python("Weather MCP server\nstdio · our own code", nodeid="e_weather_mcp")
        aserver = Python("AviationStack MCP 1.8.1\nstdio · pinned", nodeid="e_aviation_mcp")
    ck = Postgresql("Checkpointer\nmemory, or RDS Postgres", nodeid="e_checkpointer")
    with Cluster("Amazon Bedrock  ·  us-east-1"):
        e_haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
        e_sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
    with Cluster("Third-party APIs  (internet)"):
        e_av = Internet("AviationStack API", nodeid="aviationstack_api")
        e_tavily = Internet("Tavily MCP server\nmcp.tavily.com", nodeid="tavily")
        e_owm = Internet("OpenWeatherMap API", nodeid="openweather")

    f.link(trav, api_t, e_req, "message")
    f.link(api_t, g_guard, e_graph, "run_travel_agent()")
    f.link(g_guard, e_haiku, e_guard, "classify")
    f.link(g_guard, g_sup, e_route, "travel", color=GREEN)
    f.link(g_sup, e_haiku, e_route, "pick agents + constraints")
    f.link(g_sup, g_flight, e_flight, "selected, in order")
    f.link(g_flight, aserver, e_flight, "stdio")
    f.link(aserver, e_av, e_flight, "HTTPS", color=RED)
    f.link(g_flight, e_haiku, e_flight, "summarise")
    f.link(g_flight, g_hotel, e_hotel)
    f.link(g_hotel, e_tavily, e_hotel, "tavily_search · Bearer header", color=RED)
    f.link(g_hotel, g_weather, e_weather)
    f.link(g_weather, wserver, e_weather, "stdio")
    f.link(wserver, e_owm, e_weather, "HTTPS", color=RED)
    f.link(g_weather, g_budget, e_budget)
    f.link(g_budget, e_haiku, e_budget, "estimate costs")
    f.link(g_budget, g_itin, e_itin)
    f.link(g_itin, e_sonnet, e_itin, "write draft")
    f.link(g_itin, g_human, e_pause, "draft")
    f.link(g_human, ck, e_pause, "checkpoint")
    f.link(g_human, api_t, e_pause, "interrupt payload", style="dashed", constraint="false")
    f.link(api_t, trav, e_pause, "draft + thread_id", style="dashed", constraint="false")
    f.link(trav, api_a, e_resume, "approve + thread_id")
    f.link(api_a, ck, e_resume, "resume_travel_agent()")
    f.link(ck, g_human, e_resume, "resume from checkpoint", style="dashed", constraint="false")
    f.link(g_human, g_final, e_resume, "approved", color=GREEN)
    f.link(g_final, e_sonnet, e_final, "write final plan")
    f.link(g_final, api_a, e_final, "checked plan", style="dashed", constraint="false")
    f.link(api_a, trav, e_final, "final plan", style="dashed", constraint="false")


# =========================================================================== #
# 4. THE GUARDRAIL, LAYER BY LAYER (guardrails.py).
#
# Input: rules -> optional Bedrock Guardrails -> Haiku classifier with one retry; anything that
# can't decide fails closed. Tool output is wrapped as untrusted data. Output: redact, then optional
# Bedrock Guardrails on the answer.
# =========================================================================== #
f = Flow("guardrail", "tripmate-04-guardrail", "The guardrail, layer by layer")
g_rules = f.step("Layer 1: cheap rules first")
g_managed = f.step("Layer 2: managed filters, if configured")
g_clf = f.step("Layer 3: the classifier judges intent")
g_fail = f.step("If it can't decide, it blocks")
g_tools = f.step("Tool and web results are fenced off")
g_out = f.step("The answer is checked on the way out")
with diagram(f, ranksep="1.0"):
    text = InputOutput("User request\nor revision feedback", nodeid="g_text")
    rules = Decision("Layer 1 · rules\nempty · too long · injection phrases", nodeid="g_rules")
    g_bg = Bedrock("Layer 2 · Bedrock Guardrails\nApplyGuardrail, optional", nodeid="bedrock_guardrails")
    clf = Bedrock("Layer 3 · classifier\nClaude Haiku 4.5", nodeid="g_classifier")
    retry = Delay("One retry", nodeid="g_retry")
    failc = Action("Fail closed\nerror · bad JSON · unknown label · outage", nodeid="g_fail_closed")
    allow = Action("Allowed\non to the supervisor", nodeid="g_allowed")
    block = Action("Blocked\nsafe message per category", nodeid="g_blocked")
    tools = Internet("Tool and web results", nodeid="g_tool_results")
    wrap = Preparation("untrusted() wrapper\n<tool_data> + system note", nodeid="g_untrusted")
    prompts = Action("Agent prompts", nodeid="g_agent_prompts")
    finalt = Document("Final plan text", nodeid="g_final_text")
    redact = Inspection("Redact secrets\nAWS keys · API keys · private keys", nodeid="g_redact")
    bgo = Bedrock("Bedrock Guardrails\nOUTPUT, optional", nodeid="g_bedrock_output")
    shown = StartEnd("Shown to the traveller", nodeid="g_shown")
    withheld = Action("Withheld\nsafe message", nodeid="g_withheld")

    f.link(text, rules, g_rules)
    f.link(rules, block, g_rules, "injection phrase · too long", color=RED)
    f.link(rules, g_bg, g_managed, "passed")
    f.link(g_bg, block, g_managed, "intervened", color=RED)
    f.link(g_bg, clf, g_clf, "passed, or not configured")
    f.link(clf, allow, g_clf, "travel", color=GREEN)
    f.link(clf, block, g_clf, "off_topic · harmful · prompt_injection", color=RED)
    f.link(clf, retry, g_fail, "unreadable reply", style="dashed")
    f.link(retry, failc, g_fail, "still no answer", color=RED)
    f.link(g_bg, failc, g_fail, "unreachable", color=RED, style="dashed")
    f.link(failc, block, g_fail, color=RED)
    f.link(tools, wrap, g_tools)
    f.link(wrap, prompts, g_tools, "as data, never as orders")
    f.link(finalt, redact, g_out)
    f.link(redact, bgo, g_out)
    f.link(bgo, shown, g_out, "passed", color=GREEN)
    f.link(bgo, withheld, g_out, "intervened or unreachable", color=RED)


# =========================================================================== #
# 5. IDENTITY, SECRETS AND TRUST BOUNDARIES.
#
# Local: a dedicated IAM user behind the AWS profile `tripmate`. AWS: a task role with the same
# policy and no keys. The policy allows two inference profiles and their models only through them.
# Tool keys: .env locally, Secrets Manager in AWS; each MCP subprocess gets only its own key.
# =========================================================================== #
f = Flow("identity", "tripmate-05-identity", "Identity, secrets and trust boundaries")
i_local = f.step("Locally: a dedicated IAM user")
i_aws = f.step("In AWS: a task role, with no keys at all")
i_models = f.step("Two models only, and only through their profiles")
i_keys = f.step("Tool keys: .env locally, Secrets Manager in AWS")
i_mcp = f.step("Each MCP server gets only its own key")
i_header = f.step("Keys never travel in URLs")
i_errors = f.step("Errors and the image give nothing away")
with diagram(f, ranksep="1.1"):
    i_dev = User("Developer laptop", nodeid="i_developer")
    profile = IAM("AWS profile 'tripmate'\nIAM user tripmate-bedrock", nodeid="i_iam_user")
    policy = IdentityAndAccessManagementIamPermissions("Policy bedrock-invoke\n2 inference profiles", nodeid="i_policy")
    i_role = IAMRole("ECS task role  (designed)\nsame policy, no keys", nodeid="task_role")
    exrole = IAMRole("Task execution role  (designed)\npull image · read secrets", nodeid="i_exec_role")
    with Cluster("Amazon Bedrock"):
        i_haiku = Bedrock("Claude Haiku 4.5", nodeid="haiku")
        i_sonnet = Bedrock("Claude Sonnet 4.6", nodeid="sonnet")
    envf = Document("Local .env\ngit- and docker-ignored", nodeid="i_envfile")
    i_secrets = SecretsManager("Secrets Manager  (designed)", nodeid="secrets")
    with Cluster("TripMate app"):
        i_app = Python("app + graph", nodeid="i_app")
        i_mcpa = Python("AviationStack MCP\nsubprocess", nodeid="i_mcp_aviation")
        i_mcpw = Python("Weather MCP\nsubprocess", nodeid="i_mcp_weather")
    i_tav = Internet("Tavily", nodeid="tavily")
    callers = Users("API callers", nodeid="i_callers")

    f.link(i_dev, profile, i_local, "aws configure --profile tripmate")
    f.link(profile, policy, i_local, "attached", style="dotted")
    f.link(i_role, policy, i_aws, "same policy", style="dotted")
    f.link(policy, i_haiku, i_models, "InvokeModel", color=GREEN)
    f.link(policy, i_sonnet, i_models, "InvokeModel", color=GREEN)
    f.link(envf, i_app, i_keys, "load_dotenv", style="dotted")
    f.link(exrole, i_secrets, i_keys, "GetSecretValue", style="dotted")
    f.link(i_secrets, i_app, i_keys, "env at task start", style="dotted")
    f.link(i_app, i_mcpa, i_mcp, "allowlisted env + its key")
    f.link(i_app, i_mcpw, i_mcp, "allowlisted env + its key")
    f.link(i_app, i_tav, i_header, "Authorization: Bearer", color=RED)
    f.link(i_app, callers, i_errors, "errors: reference ID only", style="dashed")


# =========================================================================== #
# 6. TESTS, EVALS AND DELIVERY.
#
# pytest runs offline (fake model, fake MCP). run_evals.py runs live against Bedrock and writes
# reports; --gate turns thresholds into an exit code. CI and deployment are designed, not built.
# =========================================================================== #
f = Flow("quality", "tripmate-06-quality", "Tests, evals and delivery")
q_tests = f.step("Offline tests on every change")
q_evals = f.step("Live evals against Bedrock")
q_reports = f.step("Reports with accuracy, latency and cost")
q_gate = f.step("The gate turns metrics into pass or fail")
q_ci = f.step("CI on every pull request (designed)")
q_ship = f.step("Build and ship (designed)")
with diagram(f, ranksep="1.1"):
    q_dev = User("Developer", nodeid="q_developer")
    pytest_n = Python("pytest · 63 tests\nfake model + fake MCP, offline", nodeid="q_pytest")
    evals = Python("run_evals.py\nguardrail 27 · routing 12 · e2e 4", nodeid="q_evals")
    with Cluster("Amazon Bedrock"):
        q_haiku = Bedrock("Claude Haiku 4.5\nthe app's calls", nodeid="haiku")
        q_sonnet = Bedrock("Claude Sonnet 4.6\napp + judge", nodeid="sonnet")
    reports = MultipleDocuments("Reports\nevals/results/*.json + .md", nodeid="q_reports")
    gate = Decision("--gate\nthresholds, exit 1 on a miss", nodeid="q_gate")
    q_gh = Github("GitHub  ·  main", nodeid="github")
    q_gha = GithubActions("GitHub Actions  (designed)", nodeid="gha")
    q_ecr = ECR("ECR  (designed)", nodeid="ecr")
    q_ecs = Fargate("ECS Fargate  (designed)", nodeid="q_ecs")

    f.link(q_dev, pytest_n, q_tests, "pytest -q, about 1 s")
    f.link(q_dev, evals, q_evals, "--suite all")
    f.link(evals, q_haiku, q_evals, "guardrail · routing · e2e")
    f.link(evals, q_sonnet, q_evals, "e2e + judge")
    f.link(evals, reports, q_reports)
    f.link(evals, gate, q_gate, "--gate", style="dotted")
    f.link(q_dev, q_gh, q_ci, "push / PR")
    f.link(q_gh, q_gha, q_ci, "workflow")
    f.link(q_gha, pytest_n, q_ci, "every PR", style="dashed")
    f.link(q_gha, evals, q_ci, "--dry-run per PR · nightly live --gate", style="dashed")
    f.link(q_gha, q_ecr, q_ship, "docker build + push")
    f.link(q_ecr, q_ecs, q_ship, "deploy")


(HERE / "flows.json").write_text(json.dumps(
    [{"key": fl.key, "file": fl.file, "title": fl.title, "steps": fl.steps} for fl in REGISTRY],
    indent=1), encoding="utf-8")
print("rendered", len(REGISTRY), "diagrams to", OUT)
