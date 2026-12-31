# Anya and Prop

Status: draft. Date: 2026-12-20.

Anya is a general-purpose agent. Memory, chat, and Hermes tools stay its ordinary work. When a task is to place a payload on channels and measure the result, Anya uses Prop. That includes promotion, propaganda, advertising, and other campaigns of the same kind.

On those tasks Anya plans in Prop, executes due rows on live channels, writes measured counts back, and revises the remaining plan. Prop is the record, the lab, and the score. Anya is the actor.

COVID, apps, president, and play remain Prop map scenarios. Plate is the campaign template: `prop/data/sessions/plate.json`.

## Current state

Prop already stores channels, payloads, chances, costs, tech trees, and campaign sessions in `prop/data/channels.sqlite`. Session replay in `prop/record/sessions.py` is a two-state machine: free, then carrying. Carrying follows the install chance. Map configs already use multi-state stages.

`python -m sim.serve` on port 8766 already serves:

| Now | Path |
|---|---|
| Country record | `GET /api/record/country/<iso>?date=` and `/entities?q=` |
| Channels | `GET /api/channels/tree`, `/graph`, `/<id>?date=`; `POST/PATCH/DELETE /api/channels` |
| Payloads | `GET /api/payloads`; `POST /api/payloads`, `/grades`, `/capabilities`; `PATCH/DELETE /api/payloads/<id>` |
| Map session log | `GET /api/session/<config>` |
| Map simulate | `POST /api/simulate` as an NDJSON stream |

`GET /api/payloads` returns the full payload picture, including session growth. A channel flow write requires a publisher and a citation. A missing count stays missing.

Anya today has memory, chat, and Hermes tools. Prop tools, campaign HTTP, measured actuals, and live execution are unbuilt. Prop lives at `prop/` in this tree. No Prop virtualenv is present.

## Terms

| Term | Meaning |
|---|---|
| Payload | A product, offer, message, or piece of creative |
| Channel | A platform, account, placement, outlet, or site |
| Flow | How many people that channel reaches |
| Chance | Probability those people take the named action when the payload arrives |
| Session | One campaign. The dated log is the plan |
| Map session | `GET /api/session/<config>`: the compiled log of a map config |
| Fork | Copy a campaign session through today, then change the remaining log. The earlier session stays |
| Score | Planned campaign counts against measured counts. Map `score.json` stays checkpoint scoring for map runs |

Design rule: `chance × flow` is how many happen. Session replay multiplies a shaped chance by people still free on that channel. The chance changes with how many already carry the payload.

Session log ops today: `seed`, `add`, `wave`, `migrate`, `close`. `add_sub`, `add_bigger`, and `add_bigger_sub` are cost shapes from the channel tree when the add target sits there.

## Invariants

1. A missing count stays missing.
2. A stored count names its source: publisher and citation.
3. A planned number and a measured number stay distinct. The next fork uses the measured flow and chance.
4. Facts from `web` or `x_search` enter Prop only with a source.
5. Lasting campaign findings go to long-term memory. The session, plan, and actuals stay in Prop.
6. Account credentials live in Station secrets.

## Campaign model

A person on a channel occupies one state of a payload. The current campaign replay uses free and carrying. A campaign that needs a funnel adds the states it measures, for example saw, clicked, installed, paid, retained, and churned.

Each arrow is a chance. Replay moves `chance × people still in the leaving state`. Retain is a daily chance to stay or leave. Revenue is a count on paid. A missing chance leaves that arrow and every later state blank.

Session counts are stored per payload, channel, state, and day. Measure writes the same states from the live accounts.

Effect `kind` today is `chance` or `offset`. A campaign that needs another effect, state, action, cost, or replay rule gets that rule in Prop, then the campaign uses it.

## Campaign loop

Anya runs this loop when the current task uses Prop. Other tasks keep Anya’s ordinary tools.

1. **Read the payload.** Name, offer or message, markets, rivals, owned channels, and published counts.
2. **Read the world.** Country record, channel tree, current flows, chances, and rival payloads.
3. **Design.** Create or revise the payload, creative grades, native techs, states, and the effects those grades need.
4. **Plan.** Choose channels by flow, overlap, and cost. Write the dated log. Points are the budget. Simulate before spending. If Prop cannot represent the campaign, extend Prop, then plan again.
5. **Execute.** Carry out the next due log row. Record what was done, on the day it was done.
6. **Measure.** Read followers, reach, and the count in each payload state the campaign uses, plus spend, revenue, and remaining budget. Write those counts with source, date, and method `measured`.
7. **Adjust.** Score planned state counts against the measured result. Update flow and chance. Fork from today. Change the remaining log.
8. **Remember.** On a Prop task, working memory holds the payload, session id, bank, and next due row.

## Execute

Prop holds the plan. Anya acts on the campaign’s real channels with Hermes tools, owned accounts, and ad accounts.

| Log row | Anya does |
|---|---|
| `add` | Put the current payload grade on that channel: post, listing, placement, or creator deal. Cost follows the tree shape: add, add_sub, add_bigger, or add_bigger_sub |
| `wave` | Run the creative again on a channel already carrying the payload |
| `migrate` | Move the payload onto the parent channel and stop the child placements the plan drops |
| `close` | Stop using that channel from that date |
| grade or tech | Ship the new creative or product change the plan bought, once that purchase is a dated Prop row |

Hermes `image_gen`, `file`, `terminal`, `web`, and `tts` produce and place the work. `video_gen` is available when `[media] video = true`. `send_message` reports progress to the owning chat.

A row whose channel has missing flow, missing chance, or missing credentials stays unexecuted. Anya records the block and plans around it.

## Measure

After each executed row, and on the campaign cadence, Anya writes:

- channel flow: followers, reach, or audience, with the platform as source
- payload result: the count in each state the campaign uses
- spend, revenue, and remaining points
- chance, when the result and the leaving-state count are both known: measured arrivals divided by people who could still take that arrow

The score does not rewrite history.

## Prop HTTP

Keep the map routes. Add compact agent JSON. `view.json` stays a map file. `/api/simulate` stays the NDJSON map stream.

### Read

| Status | Method | Path | Returns |
|---|---|---|---|
| Add | GET | `/api/health` | vintage, configs, runs, sessions |
| Now | GET | `/api/record/country/<iso>?date=` | place, series, sources |
| Now | GET | `/api/record/country/<iso>/entities?q=` | entity names |
| Now | GET | `/api/channels/tree` | channel tree |
| Now | GET | `/api/channels/<id>?date=` | one channel, flow, relations |
| Now | GET | `/api/channels/graph` | channel graph |
| Now | GET | `/api/payloads` | payload graph |
| Add | GET | `/api/payloads/<id>` | one payload, channels, costs, chances, states, tech tree |
| Add | GET | `/api/sessions` | campaign sessions |
| Add | GET | `/api/sessions/<id>` | session, payloads, channels, log, growth, state counts, actuals |
| Add | GET | `/api/runs` | finished runs |
| Add | GET | `/api/runs/<name>/summary` | totals, peak day, last day |
| Add | GET | `/api/runs/<name>/place/<id>?date=` | one place on one day |
| Add | GET | `/api/runs/<name>/score` | planned versus measured |
| Add | GET | `/api/jobs/<id>` | simulate job |

### Write

| Status | Method | Path | Does |
|---|---|---|---|
| Now | POST/PATCH/DELETE | `/api/channels` | create or revise a channel; flow names its source |
| Now | POST | `/api/payloads` | create a payload |
| Now | PATCH/DELETE | `/api/payloads/<id>` | revise channels, costs, chances, techs, grades, effects |
| Add | PATCH | `/api/payloads/<id>` | also write campaign states |
| Add | POST | `/api/sessions` | open a campaign session |
| Add | PATCH | `/api/sessions/<id>` | append plan rows, execution rows, and measured results |
| Add | POST | `/api/jobs/simulate` | replay a session or run a draft config; returns `{job_id}` |

Simulate writes `prop/run/<name>/`. A stored count without a source is rejected.

Files: `prop/sim/serve.py`, `prop/sim/query.py`, `prop/sim/store.py`, `prop/record/channels.py`, `prop/record/sessions.py`, `prop/record/read.py`.

## Anya tools

Schemas live in the Hermes plugin. Handlers live on the Station tool server. Station calls Prop, clips the JSON, and returns `{ok, result}` or `{ok: false, error}`. Each result fits in one turn.

| Tool | Use |
|---|---|
| `prop_status` | Prop is up; list sessions and runs |
| `prop_record` | markets, series, firms in a country |
| `prop_channels` | tree, one channel, graph, or write a channel and its measured flow |
| `prop_payloads` | read or write a payload, grade, chance, state, cost, tech, effect |
| `prop_session` | open a campaign, read it, append plan, execution, state counts, and actuals |
| `prop_simulate` | start a job from a session or draft config; return the job id |
| `prop_job` | poll until done; return the summary |
| `prop_runs` | summary, place, score, or log of a finished run |

```toml
[prop]
enabled = true
url = "http://127.0.0.1:8766"
root = "prop"
python = ""
autostart = true
```

`root` is relative to the Station tree. An empty `python` uses the interpreter that can import Prop’s requirements. Enable toolset `prop` beside `anya` and `station`. If Prop is down, `prop_status` reports it and the other Anya tools still run. When `autostart` is true, Station launches `python -m sim.serve` from `root`.

On a turn that uses Prop, the notes say: plan in Prop, execute the next due row, write measured results back, adjust from those results, extend Prop when the campaign needs a rule Prop lacks, and store lasting findings with `add_memory`. Other turns keep Anya’s ordinary notes.

Anya may edit Prop schema, session ops, simulate, and the HTTP API when a campaign needs a rule Prop lacks. The change is recorded. Existing sessions keep their earlier results.

Files:

- `src/station/prototypes/anya/plugin_files/__init__.py`
- `src/station/prototypes/anya/plugin_files/plugin.yaml`
- `src/station/prototypes/anya/tools.py`
- `src/station/prototypes/anya/prototype.py`
- `config/prototypes/anya/config.toml`
- `anya/anya-design.md`

## Order

1. Read APIs and read tools: record, channels, payloads, sessions, runs.
2. Write APIs and write tools: payload, channel, session log.
3. Simulate a real campaign session on the Plate pattern.
4. When that campaign needs an effect, state, action, or rule Prop lacks, extend Prop and replay.
5. Execute one due row on a real owned channel. Write the measured state counts back.
6. Score plan against actuals. Fork. Adjust the remaining log. Repeat.

## Out of scope

Anya remains a general-purpose agent. Map embedding in chat. Full `view.json` in a tool result. Play-mode virus sessions. MCP. Skills. Hermes terminal as the Prop interface.

## Check

1. Prop down: `prop_status` reports it; memory and chat tools still work.
2. `prop_record` for one market and date returns series and sources.
3. Anya creates a payload, puts it on a sourced channel, and reads back flow, chance, and cost.
4. Anya writes a session log, simulates it, and reads growth from `prop_job`.
5. Anya executes one due row, then writes measured flow and state counts with source and date.
6. The score shows planned versus measured. The next fork uses the measured count.
7. A channel count with no source is rejected. A missing count stays missing.
8. A revised session leaves the earlier session in place.
9. A Prop tool result fits in one Hermes turn.
10. Lasting campaign findings are in long-term memory. The session, plan, and actuals stay in Prop.
11. A campaign that needs a new effect kind gets that effect in Prop, and the next simulate uses it.
12. A campaign that needs a funnel gets those states in Prop. Replay moves people along the arrows. A missing chance leaves later states blank.
13. A turn that does not use Prop still has memory, chat, and Hermes tools.
