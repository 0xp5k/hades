# What a model report establishes

A model can finish a turn, report a cost and still write an unsupported conclusion. Hades keeps those observations separate. The [agent evaluation guide](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) distinguishes what a transcript says from what an independent assessment establishes.

## Research claims

The [research export](../engine/api.py) includes `claim_verification: "not_assessed"` on each row. The legacy `status` field says `supported` even on pending and rejected records. It has no evidentiary meaning for the written claim. The `bucket` field describes the recorded checks. Those checks do not grade the model's explanation.

For example, suppose an assistant writes “The library will open on Friday because the renovation is complete.” A published timetable can support the opening date while leaving the reason unknown. A reviewer would need separate evidence for the cause. A second model repeating the sentence adds no independent evidence. This distinction matters when reviewing both citation coverage and the support each source actually provides. [Liu et al., Evaluating Verifiability in Generative Search Engines](https://arxiv.org/abs/2304.09848)

## Reviewing a finding

The Findings page shows the recorded fault line and puts check output ahead of the collapsed **Model claim** section. A missing line stays missing, even on a confirmed record. A completed check can have no recorded output. Its status and its output are separate fields.

The Plan view labels worker notes, summaries and closure explanations as unverified. “Goal closed” describes a recorded decision. It gives no independent assessment of the explanation.

In a browser JSON export, an absent fault line is `null`. The original prose stays in `claim_unchecked` alongside `claim_verification: "not_assessed"`. Markdown exports label model claims and render their contents as literal text. These display choices leave the saved record and automated decisions unchanged.

## Model endings

The detailed usage report at `GET /api/usage?history=1` adds one `model_endings` object per task. Each finished, counted run contributes once, based on the final recognizable provider record. The totals cover all history for that task. They are independent of token and cost availability.

| Field | What the final record says |
| --- | --- |
| `completed` | The provider reported a completed turn. This says nothing about the correctness of its answer. |
| `limited` | An explicit turn, budget, context or output limit ended the response. |
| `failed` | The provider reported an error or failed turn. |
| `other_stop` | A different stop reason was recorded, such as a refusal. |
| `unknown` | The last record was absent, ambiguous, unreadable or a plain token footer. |

The parser uses [Codex JSON events](https://developers.openai.com/codex/noninteractive/), [Claude result messages](https://code.claude.com/docs/en/agent-sdk/typescript) and [Claude stop reasons](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons). It counts only fixed categories. It does not return model messages, error text or session IDs in these counters. Logs are self-reports and their origin is not authenticated.

## Accounting and limits

The [usage reader](../engine/usage.py) prefers complete cumulative per-model token counts when present. Otherwise it sums visible per-turn usage only for a complete stream. Per-turn figures can omit subagent work. Cost figures are SDK estimates. The reader uses the final cumulative cost for a session and can retain the last known nonzero estimate after a zeroed error. That amount may be incomplete. [Claude cost and usage semantics](https://code.claude.com/docs/en/agent-sdk/cost-tracking)

The reader inspects up to 128 KiB at the end of each log. Ambiguous counters stay missing. Multiple visible session IDs in one stream prevent attribution. A session resumed across separate log files can repeat earlier spend, so the aggregate cannot establish an invoice.

## Offline checks

The [synthetic tests](../tests/check_model_reports.py) exercise successful, limited, failed and ambiguous endings, usage gaps, duplicated cumulative costs and claim labels. They measure reporting behavior. They provide no estimate of a model's research accuracy.

The [browser regression test](../tests/check_review.cjs) runs with `node tests/check_review.cjs` when Playwright and Chromium are installed. Set `BROWSER_CHANNEL=chrome` to use an installed Chrome browser. It intercepts requests locally and uses synthetic document reviews to check the summaries, disclosure state, corrections and exports.
