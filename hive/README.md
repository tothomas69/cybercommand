# Hive → Cybernet Command

A "hive" is a set of parallel coding tasks, each in its own git worktree. Each task (a "bee") works on a branch named `bee-<slice>`. The hive keeps no state of its own, so these files report the bee lifecycle to Cybernet Command, which shows it on the HUD. You can call `bee-notify` from any script that creates, merges or removes such worktrees.

| File | What it does |
| --- | --- |
| `bee-notify` | Posts one event (`spawned`, `committed`, `merged`, `conflict`, `kept`, `reaped`, `review`) to the orchestrator. It does nothing when `HIVE_STATUS_URL` is unset, times out after 2 s, and always exits 0. |
| `post-commit` | A git hook that reports commits on `bee-*` branches. Worktrees share the main repo's hooks, so one install covers every bee. |

## Install

1. Get the hive token: Cybernet console → **Data sources** → **Hive** → *Reveal* or *Copy*.
2. Put `bee-notify` on your `PATH`.
3. Add the URL and token to your shell profile:

   ```bash
   export HIVE_STATUS_URL=https://cybercommand.example.com/api/hive/events
   export HIVE_STATUS_TOKEN=<hive token>
   ```

   `bee-notify` passes the token to curl on stdin, so it does not show in the process list.

4. Call `bee-notify` from your worktree scripts, for example:

   ```bash
   bee-notify spawned "$slice" "$(git rev-parse --short HEAD)"
   bee-notify merged "$slice" "$(git rev-parse --short HEAD)"
   bee-notify reaped "$slice"
   ```

5. Optional, per target repo: install the commit hook.

   ```bash
   cp hive/post-commit "$(git rev-parse --git-common-dir)/hooks/post-commit"
   ```

## Event → HUD state

| Event | HUD state | Progress |
| --- | --- | --- |
| spawned | WORKING | 10% |
| committed | WORKING | +10% per commit, up to 90% |
| review / merged / kept | REVIEW | 100% |
| conflict | CONFLICT | 100% |
| reaped | REAPED (disappears after 30 min) | 100% |

A WORKING bee that sends nothing for 10 minutes shows as **STALE**. That is expected when the laptop sleeps.

To give a bee a readable label, set `HIVE_TASK="myapp · export feature"` before you start it, or pass it as the fourth argument to `bee-notify`.

## API

```
POST /api/hive/events
Authorization: Bearer <hive token>
{"event": "spawned", "slice": "2", "repo": "myorg/myapp", "task": "myapp · export feature"}
```

The body can also be a list of up to 50 events. `pct` is optional and overrides the progress estimate.
