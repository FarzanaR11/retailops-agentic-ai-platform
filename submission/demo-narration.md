# RetailOps Safe Support Agent — Demo Narration & Technical Script

- **Live Deployment:** https://retailops-app-production.up.railway.app
- **Target Duration:** ~3 minutes 30 seconds (strictly ≤ 5 minutes)
- **Voiceover:** AI-generated English neural TTS (`en-US-AriaNeural` via `edge-tts`)
- **Subtitles:** Synchronized English subtitles burned into `submission/demo.mp4` (source timestamps saved in scratch build)
- **Security Note:** Zero API keys, operator tokens, webhook secrets, database URLs, or real customer phone PII are shown or spoken.
- **Transparency Note:**
  - **Part A** uses the **real deployed Railway service**, **real Neon PostgreSQL**, and **real Gemini (`gemini-3.5-flash-lite`)**.
  - **Part B** uses a **controlled Gemini HTTP 503 simulation** (`httpx.MockTransport` on `GeminiProvider` only) paired with a **real OpenRouter (`openrouter/free`)** HTTPS fallback call. No real refund or database mutation is executed.
  - Voice transcription is **not** claimed as live-verified in this demo.

---

## Scene 1 — Introduction & Live Landing Page
*(Live URL: `GET https://retailops-app-production.up.railway.app/`)*

Welcome to RetailOps, an agentic customer-support platform built for Aurora, ByteKart, and GreenLeaf. The live system runs on Railway with a persistent Neon PostgreSQL database, supervising the unmodified mock payment simulator privately inside the container. Every mutating path is protected by tenant isolation, HMAC-signed webhooks, nonce replay checks, and explicit authorization boundaries.

## Scene 2 — Health Check & OpenAPI Contract
*(Live URLs: `GET /health`, `GET /docs`)*

First, let's verify the live service health endpoint. The response confirms status ok, PostgreSQL as the active database dialect, and automatic LLM routing enabled. Opening Swagger docs shows the complete API contract, including the signed webhook endpoint, human approval queue, policy management, and operations dashboards.

## Scene 3 — Part A: Normal Operation with Real Gemini
*(Real live request captured against `POST https://retailops-app-production.up.railway.app/webhook`)*

In Part A, we send a real, HMAC-signed webhook request to the live production service for Aurora, asking about the return window for a kurti ordered online. Using a synthetic demo sender with zero customer PII, the service authenticates the signature and fresh nonce, queries the active Aurora policy version, and calls real Gemini three-point-five flash lite. It returns HTTP two hundred with an accurate ten-day regular return window and three-day sale window, at zero point zero zero zero zero six six dollars, with degraded set to false and zero refunds executed.

## Scene 4 — Unified Per-Brand Operations Dashboard
*(Live URL: `GET /ops/dashboard`, authenticated with masked approver token)*

Now let's open the live per-brand operations dashboard. The approver token is masked in a password field and never exposed on screen. Loading the dashboard pulls live data from Neon PostgreSQL and displays separate metrics for Aurora, ByteKart, and GreenLeaf, including message volume, tracked cost, latency, failures, pending approvals, and active alerts. Notice that Aurora reflects the live Gemini request we just executed, while GreenLeaf surfaces its open handover alert independently.

## Scene 5 — Human Approvals & Advisory Evidence Review
*(Live URLs: `GET /approvals`, `GET /ops/evidence`)*

For safety, refunds above two thousand BDT require explicit human approval, protected by atomic PostgreSQL state transitions against double execution. Opening the approvals queue confirms zero unintended demo refunds exist. The bonus evidence review page is strictly advisory only and never mutates a refund on its own. Voice intake is also available in the codebase, though live voice transcription is not claimed as operational in this demo.

## Scene 6 — Part B: Controlled Gemini 503 Failure & OpenRouter Fallback
*(Controlled simulation: `GeminiProvider` mocked HTTP 503 → real `OpenRouterProvider` HTTPS call)*

Next is Part B: one controlled failure case demonstrating automatic provider resilience. In this isolated run, only Gemini is injected with a simulated HTTP five zero three Service Unavailable response. No production traffic is altered and no real refund is executed. The resilient router catches the server error in two hundred six milliseconds, classifies it as an eligible http five xx failure, and automatically fails over to real OpenRouter using the free router model. OpenRouter succeeds via HTTPS, accurately extracts the refund intent, damaged-item claim, and order ID ORD-2002 with zero point nine five confidence, reports zero dollars in cost, and flags degraded as true with fallback from gemini http five xx recorded in the audit trace.

## Scene 7 — Summary & Verification Recap
*(Live URL: `GET https://retailops-app-production.up.railway.app/`)*

To summarize: RetailOps is live on Railway with Neon PostgreSQL, per-brand observability across Aurora, ByteKart, and GreenLeaf, verified real Gemini execution in normal operation, and verified automatic failover to real OpenRouter under a controlled Gemini five zero three outage. No secrets, tokens, or real customer PII were exposed, and no destructive refund actions were performed. Thank you for watching.
