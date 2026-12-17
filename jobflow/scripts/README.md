# JobFlow browser scripts

The seven entry scripts run under ego-browser v2.3.1. The Python runner assembles each program by placing the `__JOBFLOW_CONFIG_PATH__` declaration first, followed by `_shared.mjs` and then the entry script. The shared prelude owns navigation, login and verification checks, task-space handling, list filters, and atomic checkpoints. The runner assigns a private temporary checkpoint unless you supply an absolute `_checkpoint_path`. After a subprocess timeout or crash it can return a fresh nonempty checkpoint as `partial` with `stop_reason: "timeout_recovered"`.

Each config has `task_name` and an absolute `output_path`. Each run writes its JSON result to that path and emits one line starting with `__JOBFLOW_RESULT__:`. Capture the CLI’s diagnostic stream as well as stdout. On the installed macOS v2.3.1 build the CLI forwards script console lines to stderr. A distinct task name identifies a new batch. Use the same name after the user hands back a paused task space. Login and verification pauses return `auth_expired` or `paused_risk` with the data captured so far. Resolve them in the browser before resuming. Output includes source material and can include application-form snippets. Keep it in a private location.

| Script | Config fields | Result |
| --- | --- | --- |
| `boss_collect.mjs` | `cities`, `keywords`, `known_external_ids`, `max_jobs_per_keyword` (25), `max_pages_per_keyword` (4) | Recommendations and city–keyword search. Opt out of recommendations with `include_feed: false`. BOSS records include `contacted_job_ids` and its compatibility alias `already_contacted_ids`. The job and page limits apply to each city–keyword pair. For a city outside the built-in map, pass its nine-digit BOSS code as the city or supply `city_codes` as a map from city names to codes. |
| `xhs_collect.mjs` | `keywords`, `known_note_ids`, `max_new_posts_per_keyword` (15), `scan_feed`, absolute `poster_dir` | Feed and latest-first search results. Notes include body text, author replies, and up to four PNG posters when text lacks a full JD or application instructions. Posters are deduplicated by URL and SHA-256 hash. |
| `shixiseng_collect.mjs` | `cities`, `keywords`, `known_external_ids`, `max_pages_per_keyword` (4), `include_feed` (true) | Internship records from search and the general feed. Salary, attendance, and publish-time strings come from visible site text. |
| `portal_collect.mjs` | `targets` with `company_id`, `company_name`, `url`, `keywords`, `cities`, `max_items` (20), optional `max_pages` (6), plus `known_external_ids` | `official_portal_ego` records. Identifiers are scoped by company. Supports rendered job links, Moka-style job identifiers, and recognizable SPA search and pagination controls. If a site exposes no usable search controls, the script filters visible results locally. |
| `portal_inspect.mjs` | `portal_url`, optional `company_name` and `job_title` | Read-only field inventory, upload accept types, open questions, login status, and a bounded browser snapshot excerpt. |
| `boss_send.mjs` | `mode` (`prefill_only` by default), `daily_limit` (20), `sent_today_count`, optional `delay_seconds` and `dwell_seconds`, and `items` with `opportunity_id`, `source_url`, `company_name`, `job_title`, `greeting_text` | Item outcomes and kept tab labels. Disable BOSS preset or automatic greetings before starting. Opening a chat may otherwise trigger a greeting on the platform. Delays must stay within 45–120 seconds between items and 8–15 seconds before action. Explicit `auto_send` can send a live message. A greeting is `verified_sent` once the outgoing bubble persists without visible send errors. Reconcile any `outcome_unknown` in the kept tab before continuing. |
| `portal_fill.mjs` | `mode: "fill_and_pause"`, `items` with `opportunity_id`, `portal_url`, `company_name`, `job_title`, absolute `resume_pdf_path`, `profile_fields`, `portal_answers`, `open_answers` | Upload and fill outcomes, remaining required fields, and kept tab labels. Review each kept tab and submit manually. |

The BOSS, Xiaohongshu, and Shixiseng collectors accept `max_pages_budget`, `max_details_budget`, `blocked_companies`, and `excluded_title_keywords`.

Portal profile fields accept `name`, `phone`, `email`, `school`, `major`, `graduation`, and `portfolio_url`. Key `portal_answers` by field label, inspected field ID, DOM ID, field name, or selector hint. Supply open answers as `[{ "question": "…", "answer": "…" }]`. Existing values populated by the ATS are preserved. Custom widgets, embedded forms, and ambiguous controls can require manual completion. Supply the final HTTPS application URL when a portal redirects between origins.

To validate syntax from the repository root, run

```sh
for file in jobflow/scripts/*.mjs; do
  node --check "$file" || exit
  case "$file" in
    */_shared.mjs) continue ;;
  esac
  cat jobflow/scripts/_shared.mjs "$file" | node --input-type=module --check || exit
done
```
