"""The new pipeline (D-042): source, screen, research and opportunities, optional playbook, verify and propose.

Phase 0 holds the foundation every later stage runs on:

* `base`      strict Pydantic base model (D-044) and strict JSON parsing for model output
* `enums`     stages, task and company states, termination reasons
* `states`    the only place task and company states change
* `budget`    reservations on the existing budget ledger before every paid call
* `gateway`   the single path to paid providers: idempotent, bounded retries, alternatives, then unknown
* `tasks`     durable research tasks: idempotent enqueue, leases, restart recovery, termination reasons
* `untrusted` external content is screened and wrapped as data before any prompt
* `llm`       structured model calls through the existing gateway, charged to the engine budget
* `providers` interfaces for Places (Apify Maps), Jobs (Apify Indeed), Reviews (DataForSEO) and Search, with mocks
"""
