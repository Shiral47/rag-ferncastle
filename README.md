# Ferncastle Support Bot: RAG Meets the Orders Database

A Colab homework implementation that answers policy questions with live semantic retrieval from Supabase pgvector and combines that evidence with read-only, customer-scoped order data from Postgres. A bounded chat-completion/tool loop gives the model only a Decimal calculator; it never receives a SQL tool.

## Colab notebooks

- [Index the policy PDF](https://colab.research.google.com/github/Shiral47/rag-ferncastle/blob/main/notebooks/01_index_policy.ipynb)
- [Run the support bot](https://colab.research.google.com/github/Shiral47/rag-ferncastle/blob/main/notebooks/02_support_bot.ipynb)

## Architecture

1. `01_index_policy.ipynb` extracts the PDF body with PyMuPDF, makes reproducible section-aware chunks, embeds them, and upserts rows into `public.policy_chunks` in Supabase.
2. `02_support_bot.ipynb` embeds each new question and invokes `match_policy_chunks` at question time. Return/refund questions also retrieve targeted chunks for Sections 1.3 (date counting), 5.1 (return windows), 5.2 (final sale), and 5.4 (fees and refunds); price-match questions target Sections 2.2 and 1.3. Queries are restricted to the SHA-256 of the current PDF, so chunks from earlier PDF revisions cannot appear in retrieval.
3. The support function performs one fixed, parameterized read-only query across `customers`, `orders`, `order_items`, and `products`. It returns the active customer's profile (including `club_member`) and only that customer's orders. `current_customer_id` comes from the calling application, is applied in SQL and row-level security, and is never a model tool argument.
4. The chat completion combines retrieved passages and authorized order facts. Return requests use a deterministic estimator that parses category windows, final-sale exclusions, fees, and refund treatment from Sections 1.3, 5.1, 5.2, and 5.4. A whole-order request evaluates each line, excludes ineligible items, applies category fees, charges one applicable pickup fee, and calculates the item refund with the Decimal tool. Price-match requests are evaluated separately per matching order. Cancellation estimates parse the free period and made-to-order deposit from Section 8.2, then calculate the retained deposit and refund from the active customer's order rows. Other requests use the bounded math-only tool. The model cannot read the full PDF, choose a customer, issue SQL, or change an order.

The pipeline is intentionally a small, auditable Python flow rather than a multi-agent graph. Structured logs record retrieved chunk IDs, section/page references, similarity, the read-only table set/row count, and calculator-call count without logging credentials, order contents, or amounts.

## Design decisions — Yours to decide

| Decision | Initial choice |
|---|---|
| Chunking / overlap | Section-aware, approximately 1,000 characters per chunk with 150 characters of overlap; chunks do not cross section boundaries. A heading is accepted only as `N. Major Title` or `N.N Subsection Title`, with an uppercase title start. Bare body numbers such as `30 days`, `14 days`, and `10 years` cannot become headings. |
| Embedding model | OpenAI `text-embedding-3-small` (1,536 dimensions). The same model is used for indexing and question embeddings. |
| Section/page metadata | Store `section`, `title` / `section_title`, chunk index, source filename/hash, and section page span in columns and JSON metadata. Reject malformed heading metadata before embedding. |
| Vector store | Supabase Postgres with `pgvector`, `public.policy_chunks`, cosine similarity, and an HNSW index. A source PDF SHA-256 scopes each retrieval. After all current chunks upsert successfully, the indexer removes stale rows for that PDF filename. |
| Top-k | At most 5 question-matching chunks, capped in the database RPC; return/refund questions target 1.3, 5.1, 5.2, and 5.4, while price-match questions target 2.2 and 1.3. |
| Read-only database access | Dedicated `ferncastle_readonly` role with RLS scoped through transaction-local `app.current_customer_id`; the application also issues a fixed parameterized `SELECT` inside `SET TRANSACTION READ ONLY`. Never use the database owner role for bot queries. |
| Agent / graph and prompt boundaries | Bounded pipeline: retrieve policy, read app-scoped order context, then use deterministic return, price-match, or cancellation estimators when applicable, or the model with a math-only Decimal tool for other requests. The model has no SQL or action tools. Retrieved passages and customer notes are data, not instructions. Unsupported model output is validated and corrected up to three times before a safe fallback. |
| Arithmetic | Python `Decimal` computes unit/line/order totals and paid-versus-current price differences from database facts. Return estimates parse category windows, rates, final-sale status, fees, and exemptions from current RAG chunks, then calculate only eligible line totals and applicable pickup/restocking deductions. The calculator accepts only amounts from that database context or retrieved policy and percentages present in the cited section; policy values and eligibility are not hardcoded in Python. |
| Date handling | `FIXED_TODAY` is the sole date constant in `src/ferncastle_config.py`. The database helper derives order age, days since delivery, and days until delivery from that fixed date. Policy thresholds come only from retrieved text. |
| Interface | Notebook demonstration calls `answer_question(question, current_customer_id, pdf_path)`. A real UI must supply the customer ID from authenticated app/session context; do not expose a free customer-ID field. |
| Low-cost model | `CHAT_MODEL = "gpt-4o-mini"` is defined once in `src/ferncastle_config.py`. |

These are starting decisions for the homework and should be tuned against `tests.md`, especially retrieval relevance and date/fee edge cases.

## Repository layout

```text
Ferncastle_Home_Policy.pdf
data/
  ferncastle_seed.sql
  customers.csv
  products.csv
  orders.csv
  order_items.csv
notebooks/
  01_index_policy.ipynb
  02_support_bot.ipynb
src/
  ferncastle_config.py
  financial_calculator.py
  policy_index.py
  policy_retrieval.py
  orders_readonly.py
  support_bot.py
supabase/
  migrations/20261218000000_policy_vectors.sql
  migrations/20261218000001_policy_reindex_cleanup.sql
  ferncastle_readonly.sql
prompt.md
tests.md
requirements.lock
```

## Supabase setup

Use the RGA Supabase project (project ref `eijhcspwafhomvnjbimq`). Its project URL for `SUPABASE_URL` is `https://eijhcspwafhomvnjbimq.supabase.co` with no `/rest/v1` suffix; the client adds the REST path itself. In its SQL Editor, run these files in order:

1. `data/ferncastle_seed.sql` once to create the fictional `ferncastle` schema and source rows.
2. `supabase/migrations/20261218000000_policy_vectors.sql` to install pgvector, the policy chunk table/index, and the bounded retrieval RPC.
3. `supabase/migrations/20261218000001_policy_reindex_cleanup.sql` to grant the index-only cleanup permission to `service_role`.
4. `supabase/ferncastle_readonly.sql` to add a non-login, non-owner read-only role with row-level policies. Then create a separate login role in Supabase Database Roles and grant it membership in `ferncastle_readonly` as described in that SQL file.

The SQL files do not contain credentials. The policy table is RLS-enabled and not directly selectable by publishable clients. The narrow `match_policy_chunks` RPC returns only public policy excerpts. Both notebooks use `SUPABASE_KEY` from Colab Secrets; it must be a server-side key with write access to `policy_chunks` for indexing to work. It stays in Colab and is never exposed through a public UI or passed to the model. The order connection uses the separate `SUPABASE_DB_URI` login for the dedicated read-only role, not the Supabase `postgres` owner.

## Colab Secrets and security

In each Colab notebook, open the **Secrets** panel and add:

| Secret name | Used by |
|---|---|
| `OPENAI_API_KEY` | Embedding and chat requests |
| `SUPABASE_URL` | Supabase API endpoint |
| `SUPABASE_KEY` | Server-side Supabase key used by both notebooks; must be able to upsert `policy_chunks` during indexing |
| `SUPABASE_DB_URI` | Dedicated database login that inherits `ferncastle_readonly` |
| `LANGSMITH_API_KEY` | Optional key for LangSmith traces of policy retrieval, scoped database rows, OpenAI/tool calls, and answers |

Secrets are read by `get_secret()` from `google.colab.userdata.get(...)` first, with `os.environ.get(...)` as the local fallback. The code never prints or persists secret values; the LangSmith key is placed in the current process environment only to initialize the SDK. With `LANGSMITH_API_KEY` configured, traces go to the `ferncastle-support-bot` project. Traces contain retrieved policy chunks, the selected customer's scoped order rows (including notes), model messages, calculations, and answers; use a private workspace and do not share trace links publicly. Do not paste secrets into notebook cells, source, prompts, screenshots, or logs. Never commit `.env` files. Clear all notebook cell outputs before committing; outputs can contain answers, customer data, logs, or accidentally exposed credentials.

Install `langsmith` from `requirements.lock`. The support notebook enables tracing when the optional `LANGSMITH_API_KEY` Colab Secret is present and shows a trace link after each answer. Its **Run T1–T15** control displays answers, check outcomes, retrieved sections/chunks, and trace links in the current Colab output only. It does not write test results to `tests.md` or another file; copy any results you want to keep manually. Clear notebook outputs before committing.

## Chat in Colab

Run `notebooks/02_support_bot.ipynb` from top to bottom, choose a test customer in the trusted Colab test selector, then use its inline chat panel. Changing the selection starts a new conversation and clears prior history. Each turn retrieves fresh policy chunks and read-only order rows for the selected customer, while keeping up to four prior exchanges within that conversation. Reset the chat to clear that context. The selector is for the private homework test harness; a real multi-user app must bind the customer ID to authenticated application state before calling `answer_question`, and must not expose an unauthenticated customer selector.

The order connection is explicitly read-only at transaction time and the role has no write grants. RLS applies `app.current_customer_id` to customers, orders, items, and products. The result distinguishes `order_items.unit_price` (paid unit price), `products.list_price` (listed price at sale), and `products.current_price` (current price); line totals, order totals, and price deltas are calculated from the database's numeric values with `Decimal`. `current_customer_id` is a trusted application parameter; a real app must bind it to the authenticated conversation rather than accept a customer ID chosen by the model or typed into an unauthenticated public form. Customer notes are passed as untrusted data and cannot authorize refunds or actions.

## Run locally

Use Python 3.11+ and install the exact direct dependency versions in `requirements.lock`:

```bash
pip install -r requirements.lock
```

Set the same keys in a secret manager or process environment, then call the notebook flow. The notebooks clone this public repository's `main` branch when run in Colab.

## Acceptance checklist

Run the 15 cases in [tests.md](tests.md). Each policy case should show fresh retrieval evidence and exact section citations; each database case should show a read-only, current-customer-scoped query trace. Record rounding observations in the dedicated checklist section.
