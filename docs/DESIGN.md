# Design notes

Why Foreman works the way it does, what each choice costs, and where it stops. The
user-facing behaviour is in the [README](../README.md); the original plan is in
[SPEC.md](SPEC.md).

## The problem

An agent run is a loop of slow, paid, unpredictable calls, and some of them change things
other people see: a comment, a ticket. A process can die at any point in that loop. Starting
again repeats work and sends messages twice. Saving progress after each step helps, but not
for the step that was running: if the message left and the reply did not arrive, the saved
state cannot say whether it was sent.

## Journal replay

Each model call, tool call and approval is a numbered row: `started`, then `done` with its
result. Resuming runs the agent code again from the top, and finished steps return their
saved result. The agent stays an ordinary Python loop and needs no state machine.

The cost is that the agent code must ask for the same steps in the same order. A clock or a
random value between steps would break that, so each step's kind, name and input are compared
with the journal, and a difference stops the run instead of mixing two histories.

## At most once, then ask

Exactly-once delivery needs help from the receiver, such as an idempotency key, and a GitHub
comment has none. That leaves two choices for a write that was cut off: send it again and
risk a duplicate, or stop and risk a delay. Foreman stops. The run becomes `needs_attention`
and a person who can see the pull request answers:

| `foreman confirm <run> …` | Meaning |
|---|---|
| `yes` | It arrived. Continue. |
| `no` | It did not arrive. Continue without it. |
| `retry` | It did not arrive. Send it now. |

The dashboard offers the same three answers. `retry` is refused while the run is still executing or another process holds its lease.
Reads and model calls that were cut off are repeated without asking.

A timeout is treated like a crash. When the reply to a write is lost, the other side may have
acted on it, so reporting an error to the model would invite it to send the write again. Only
a clear refusal goes back to the model: an HTTP 4xx, a command that failed, or a connection
that was never made. `gh` reports a lost reply as a failed command too, so for comments its
error text decides.

[`bench/crash.py`](../bench/crash.py) measures this against restarting and against plain
checkpoints. The price is visible in its last column: Foreman asked a person in about a third
of the killed runs. That is high because the benchmark spends half its time inside writes.

## One executor per run

The terminal, the dashboard and a worker can all resume the same run. A lease row with an
expiry decides who does. A heartbeat thread refreshes it every third of its 30 seconds, from
its own connection, because one model call can take longer than the lease. A waiter may take
over only an expired lease. An executor that finds its lease gone stops.

Two costs: after a hard kill, the next resume can wait up to 30 seconds, and a process that
hangs without dying keeps its lease until someone kills it.

A run whose process died still says `running`. The dashboard, `runs`, `watch` and `proxy` look
for such runs once their lease has been gone for a minute. They mark them and name the next
command, but never resume on their own.

## Approval is a step

Waiting for a person is part of the journal, so it survives a restart and can last for days.
The policy may change in that time. Replay follows what the journal says was asked, because
following the new policy would shift every later step number. A tool that is now denied and
has not run yet is still stopped.

## Untrusted text

Web pages, pull request titles and logs can contain instructions. An eval case caught the
model obeying one. Tool output is fenced and the prompt says it is data, but that only lowers
the odds. The policy is the actual limit: writes wait for approval whatever the model was
persuaded to do, and browsing an unlisted host does too, because a URL can carry private text
out.

## Standard library only

SQLite, `http.server` and `urllib` cover what a personal tool needs, and the install has
nothing to audit but itself. The cost is code that a framework would have supplied: a small
SQL translation layer for Postgres, an MCP server, and RS256 verification for sign-in. A
service for many users would be better off with maintained libraries for those.

## Limits

- Workers share one database. There is no scheduling across machines beyond that, and no
  queue priorities.
- Changing an agent's code while one of its runs is waiting stops that run with a mismatch.
  There is no versioning of agent code.
- The journal stores inputs and outputs in plain text. Protect the database file.
- The eval gate in CI replays recorded model answers. It catches changes in Foreman, not in
  the model; that needs `foreman eval --record`.
