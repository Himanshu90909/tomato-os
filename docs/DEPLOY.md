# Deployment

The stack is four Python services + Postgres + Redis. Firebase Hosting alone cannot run it
(hosting serves static files and proxies to Cloud Run / Functions), so the topology is:

```
Firebase Hosting (public URL, TLS)  --rewrite **-->  Cloud Run: tomato-gateway
                                                       single container bundle:
                                                       edge :8080 -> gateway :8080
                                                                  -> control :8081 (console + eval hooks)
                                                                  -> worker  :8082 (traces, evals, shadow)
                                                                  -> agent   :8083 (refund agent)
                                                       ephemeral Postgres + Redis inside the container
```

## What is blocked and why

`firebase login` in this sandbox fails: the stored Firebase CLI session expired and Google
sign-in is interactive, so only the account owner can authorize it. There is no `gcloud`
binary and no service-account JSON here either. Nothing can be deployed to Firebase or
Cloud Run until that sign-in happens.

## One-time setup (owner)

```bash
npm i -g firebase-tools
firebase login                      # Google sign-in
firebase projects:list              # note the project id
gcloud auth login && gcloud config set project <PROJECT_ID>
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
gcloud billing projects describe <PROJECT_ID>   # billing must be enabled
```

Then either hand me a `firebase login:ci` token and a Cloud Run service account key through
the secure secret form, or run the deploy commands yourself.

## Deploy

```bash
gcloud run deploy tomato-gateway \
  --source . \
  --dockerfile infrastructure/cloudrun/Dockerfile.allinone \
  --region asia-south1 --allow-unauthenticated --memory 2Gi --cpu 2 \
  --set-env-vars GEMINI_API_KEY=...,TOMATO_EVAL_HOOKS=1,POLLINATIONS_API_KEY=...

firebase deploy --only hosting --config infrastructure/firebase/firebase.json
```

## Verify after deploy

```bash
curl https://<host>/healthz
curl https://<host>/api/eval/providers
KEY=$(curl -s -X POST https://<host>/api/eval/team -H 'content-type: application/json' \
      -d '{"rpm":60,"budget_inr":100}' | jq -r .api_key)
curl -N -X POST https://<host>/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"hi"}]}'
```

## Honest limitation

The bundled Postgres/Redis use ephemeral container storage: a restart wipes traces, teams and
cache. For durable deployment set `DATABASE_URL` to managed Postgres (Neon / Cloud SQL) and
`REDIS_URL` to managed Redis (Upstash / Memorystore). No code change needed.
