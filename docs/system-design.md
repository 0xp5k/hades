# How Hades runs a task

Hades runs locally. The server owns the work, so closing a browser tab leaves a running task alone. Restarting the server leaves saved records on disk and waits for an explicit start.

```mermaid
flowchart LR
    API[Local API] -->|Start, pause, stop| E[Task coordinator]
    D[(Task record)] -->|Saved progress| E
    E -->|Record outcomes| D
    D -->|Status and history| API
    L[Run logs] -->|Reported usage| API
```

## One turn

The coordinator reads settings and accounts for work that has finished. It checks the task's limits and pause state, then decides whether to wait, continue or finish. The planner describes units of work; when the task's `loop` is `workers`, there is none, and the coordinator queues an open unit for each free worker, which picks what to look at. Workers report what happened. Hades records check results separately from the workers' descriptions. The next turn reads the updated record.

The [coordinator](../engine/run.py) waits half a second between turns. The [browser](../engine/page.html) normally refreshes every two seconds while visible. These are independent clocks.

## Where state lives

| State | Owner | Lifetime |
| --- | --- | --- |
| Task settings | `task.json` | Survives a restart |
| Work history, relationships, checks and activity | [SQLite](../engine/graph.py) in `graph.db` | Survives a restart |
| Active processes and current coordinator | [Local server](../engine/api.py) | Current session |
| Reported tokens and costs | [Usage reader](../engine/usage.py) over completed run logs | Depends on available logs |

## Three different measures

- **Runs** count across starts and include the planner.
- **Elapsed time** starts over on each explicit start. Pausing holds new work while the clock and existing runs continue.
- **Agent time** adds individual run durations. Two concurrent ten-minute runs contribute twenty minutes of agent time over ten minutes of elapsed time.

The [model report](model-reports.md) separates how a turn ended from whether its claims were assessed. Token and cost reports describe finished runs, including failures. A missing report means the amount is unknown. A run limit does not guarantee a dollar ceiling.

## Reading an incomplete record

- **Interrupted** means the saved record contains an open run with no coordinator attached. Activity shows the latest recorded heartbeat or run start. Neither gives an exact stop time.
- The rejected total includes interrupted checks. A note counts records that carry an explicit interruption message. General errors stay unclassified.
- A failed refresh leaves the previous data visible with its last successful read time. The activity log and usage report can go stale independently.
- **Partial total** means some finished runs lack a report for that metric. Expand the missing reports list to see counts by task. An explicit zero counts as reported. Days without finished runs stay blank.
