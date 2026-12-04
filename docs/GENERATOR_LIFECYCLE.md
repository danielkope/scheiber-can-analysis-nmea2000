# Generator lifecycle, control, and Victron ownership

## Scope

This document combines the original passive lifecycle evidence with follow-on live validation of the exact generator START/STOP commands and the Victron connected-genset integration. The baseline capture remains reproducible and should not be rewritten to imply observations it did not contain.

## Signal definitions

| CAN ID | DLC | Meaning | Decode / enum | Status |
|---|---:|---|---|---|
| `0x02460B88` | 1 | generator command | `01=START`, `02=STOP` | semantics confirmed in capture; both payloads live-tested TX |
| `0x02440B88` | 1 | generator lifecycle/status | `00=OFF_IDLE`, `01=RUNNING_SETTLED`, `02/03=STARTING`, `04/05=STOPPING` | confirmed grouping |
| `0x005A1020` | 8 | generator-specific frequency | bytes 0-1 `uint16LE * 0.1 Hz` | confirmed field; generator-specific in follow-on test |
| `0x02040898` | 8 | shared/common AC telemetry | bytes 0-1 BE V, 2-3 BE Hz | not sufficient for generator state |

`02440B88#06/#07` remain abort/error candidates.

## Exact live-tested commands

```bash
cansend can2 02460B88#01   # START
cansend can2 02460B88#02   # STOP
```

The production bridge emits these only for an accepted Victron `/Start` transition. It sends one command and no automatic retry.

## START progression

```text
Victron or physical START
    |
    +-- 02460B88#01 ------------------------------> STARTING
    +-- 02440B88#02/#03 --------------------------> STARTING confirmed
    +-- 005A1020 ~= 50 Hz, held 3 s --------------> RUNNING
    +-- 02440B88#01 ------------------------------> RUNNING_SETTLED
```

The baseline capture shows the same receive-side progression. A late `#02/#03` after nominal frequency must not regress RUNNING back to STARTING.

## STOP progression

```text
Victron or physical STOP
    |
    +-- 02460B88#02 ------------------------------> STOPPING
    +-- 02440B88#05/#04 --------------------------> STOPPING confirmed
    +-- 005A1020 = 0.0 Hz ------------------------> STOPPED
    +-- 02440B88#00 ------------------------------> OFF_IDLE
```

The baseline capture ends at 0 Hz / `STOPPED`; `#00` was confirmed in later live work.

## Generator-specific frequency finding

The original capture required context gating because AC source switching also changed 0x1020-related telemetry. Follow-on live testing separated the signals more clearly: while the generator was OFF and shore remained present, `005A1020` stayed at 0.0 Hz while `02040898` still reported approximately 235 V / 50 Hz. Bridge v5.4.1 therefore treats `005A1020` as the generator-specific running milestone and `02040898` as shared/fallback AC telemetry.

## Physical state to Victron `/StatusCode`

| Bridge physical state | StatusCode |
|---|---:|
| `UNKNOWN` / stopped idle | 0 once settled evidence is available |
| `STARTING` | 1 |
| `RUNNING` | 8 |
| `RUNNING_SETTLED` | 8 |
| `STOPPING` | 9 |
| `STOPPED` | 0 |
| `OFF_IDLE` | 0 |
| actual error | 10 only when genuinely known |

## D-Bus ownership rule

The connected-genset service is:

```text
com.victronenergy.genset.scheiber
```

Victron `dbus-generator` discovers it and creates the normal connected-genset manager, typically:

```text
com.victronenergy.generator.startstop1
```

The key ownership rule is:

- genset `/Start` is **command state owned by Victron**;
- physical CAN feedback never assigns `/Start` locally;
- genset `/StatusCode` is **actual physical feedback**;
- an externally observed Scheiber START is adopted by setting manager `/ManualStart=1`;
- the manager's resulting `/Start=1` write is accepted but its duplicate CAN START is suppressed;
- an externally observed STOP clears `/ManualStart` only when the manager is manually owning the run, preserving automatic conditions.

This is what allows native Victron autostart logic, manual runs, timed runs, runtime accounting, and physical feedback to coexist.

## Timed-run validation

A native Victron timed run was exercised end-to-end. During the run:

```text
/ManualStart = 1
/ManualStartTimer > 0 and counting down
/RunningByCondition = 'manual'
/RunningByConditionCode = 1
/Runtime increasing
com.victronenergy.genset.scheiber /Start = 1
/StatusCode = 8
```

At timer expiry, Victron changed `/Start` to 0; the bridge transmitted exactly one `02460B88#02`; Scheiber reported `#05/#04`, then `005A1020=0.0 Hz`, and the bridge confirmed STOPPED.

Current gui-v2 may display only the timer icon/elapsed runtime and no longer exposes the older live +/- duration controls. That is a UI change, not a missing bridge capability. `/ManualStartTimer` remains a writable manager path.

### CLI type warning

Do not write a timer as a string. With the Venus `dbus` CLI, a plain `12000` can be interpreted as a string; `%12000` is an integer variant. A string timer can crash `dbus-generator` when it decrements the value. Prefer the UI.

## Manager restart recovery

A `dbus-generator` restart recreates `startstop1` and can initialize the remote `/Start` to zero. Without guarding, that initialization can look like a real STOP while the physical engine is already running.

Bridge v5.4.1 therefore caches manager manual/timer/condition state and, when the manager disappears while STARTING/RUNNING:

1. arms a 30 s recovery guard;
2. suppresses replacement-manager initialization `/Start=0` from CAN;
3. restores a numeric `/ManualStartTimer` first when appropriate;
4. restores `/ManualStart=1`;
5. waits for the manager to synchronize `/Start=1` and suppresses the duplicate CAN command;
6. then returns to normal command handling.

This recovery path was observed working in live logs.

Bridge 5.12.0 closes four gaps found with the simulator (`scripts/scheiber_sim.py`, `with_manager` scenarios):

- The guard used to be timed from the old manager's disappearance, so a manager that took more than 30 s to return had its `/Start=0` sent as a real STOP. The guard now counts from the replacement manager's appearance.
- A physical stop during the outage (panel STOP, dropout) now ends the guard and drops the queued `/ManualStart=1`; before, the restore could make the replacement manager start the generator again.
- A run that nobody re-claims during the guard (for example an automatic run whose condition ended during the outage) used to keep running with `/Start=0`, so neither Victron nor the GUI could stop it normally. When the guard expires it is now adopted as a manual run: visible, and stopped with one GUI tap. The bridge still never sends a STOP of its own here, because the suppressed `/Start=0` cannot be told apart from the manager's initialisation value and a slow re-claim would otherwise cause a STOP/START cycle.
- Startup resync before the manager exists no longer forces `/ManualStart=1` at once: an automatic condition may claim the run during the guard, and only an unclaimed run is adopted as manual. The adopted-manual flag is also cleared when the generator stops or Victron's ManualStart drops to 0, so a later automatic run is not mistaken for a manual one.

## House-bus frequency caveat

`0x005A1020` is measured by the generator charger on the House bus, not at the generator. With the engine running it reads 0 Hz whenever the House selector is not on Generator (capture 144.5–168.9 s: House OFF/Shore, no `04/05/00` state, frequency 0 Hz; 50 Hz again 1.6 s after the House returned to Generator). Bridge 5.11.0 confirms `STOPPED` from 0 Hz only while the House selector is on Generator; with the House elsewhere a stop is `STOPPING` (`04/05`) until `OFF_IDLE` (`00`) about 60 s later.

The opposite also holds: with the House on Shore the same charger measures shore power, about 230 V / 50 Hz, with the generator off. On 2026-12-04 a Cerbo restart on Shore (generator off) was read as "generator already running" (two charger-AC samples), and the bridge adopted it into Victron as a manual run (`/ManualStart=1`). The simulator also showed that, in normal operation, selecting Shore with the generator off confirmed `RUNNING` 3 s later from the shore 50 Hz. Since bridge 5.12.1, nominal frequency and charger AC count as running evidence only while the House selector is on Generator (and not while it is still unknown). With the House on Shore or OFF, a run is recognised from the state frames (`02`/`03` starting, `01` settled), so a run that only feeds the A/C panel shows as `RUNNING_SETTLED` from `01` after about 30 s.

## Post-stop `OFF_IDLE` caveat

`STOPPED` at 0 Hz means the engine/frequency has stopped, but the Scheiber controller may still be settling. In live testing, `02440B88#00` arrived roughly a minute later. A START sent about 15 s after STOP, before `#00`, was transmitted but ignored. A later START from `OFF_IDLE` succeeded normally.

Bridge v5.4.1 does **not** queue such an early START. The current operational rule is: after a stop, wait for `OFF_IDLE` before requesting another start. A future version can queue one Victron START until `#00` without changing the manager timer semantics.

## Startup resynchronization

If the bridge restarts while the generator is already running, it attempts to recover physical state instead of assuming OFF. Generator-specific nominal `005A1020` is the strongest evidence. Two high-AC samples from `00501020` are also used as a fast startup hint during a limited resync window; they are not treated as the sole steady-state generator proof. Both count only while the House selector is on Generator (5.12.1, see the House-bus caveat above); the settled-running state `01` counts whatever the selector shows.

The state frames are sent on a change only, not repeated: on 2026-09-02 the generator ran for 10 minutes after one `01` with no further `02440B88` frame, and `005A1020` is change-only too. The only repeating running signal is the House-bus charger AC (`00501020`, every 1.5 s). So a restart in the middle of a run is recognised within about 3 s with the House on Generator, and not at all with the House on Shore or OFF (the bridge stays `UNKNOWN` until the next state frame); waiting longer does not help.

The state frame can be requested, though. Field test 2026-12-04 (generator off, House and A/C on Shore, bridge 5.12.1 running): a payload-free extended RTR on `02440B88` (DLC 0, as the bridge already sends for the panel source frames) was answered within 1–2 ms with `02440B88#00`, twice, with no other change on the bus; the bridge logged a settled-off state and stayed `OFF_IDLE`. Capture: `data/raw/generator-rtr-2026-12-04/`. The reply during a run (expected `01`) is still to be confirmed, ideally with the House on Shore; once it is, the bridge can query this frame at startup and recognise a run whatever the House selector shows.

### Run requests carried over a bridge restart (5.12.1)

Restarting only the bridge (deploy, crash) does not restart Victron's generator manager. If it still wants a run, it writes `/Start=1` to the new bridge about a second later, before the physical state is known. Up to 5.12.0 the bridge sent a CAN START then, in every House/generator combination, which really started a generator that was off (for example after the false manual run of 2026-12-04).

Since 5.12.1, the bridge holds a `/Start=1` without CAN TX during its first 30 s if the run already existed: `ManualStart=1` when the bridge first read the manager (and not 0 since), an automatic condition, or a write that arrives before the manager has been identified (Cerbo reboot). The held request is decided once the startup resync has ended (running evidence, state `00`, or the end of the window):

- generator seen running: nothing is sent; the run continues under Victron;
- not seen running, carried-over manual run: the stale manual run is cleared (`/ManualStart=0`) and the manager's following `/Start=0` is accepted without CAN TX, so neither START nor STOP is sent. If `/Start` is still 1 five seconds later, an automatic condition wants the run too and gets its START;
- not seen running, automatic condition or a manual Start pressed during the hold: START is sent then;
- `/Start=0` during the hold (Stop pressed): nothing is sent, since no START was sent;
- a START the user requests after the bridge came up (ManualStart was 0) is sent at once.

The simulator covers these cases (`bridge_restart_*`, `user_start_shortly_after_bridge_restart`).

Limit: a real run with the House on Shore or OFF is invisible after a restart, so its Victron manual run is cleared while the generator keeps running; stop it at the Scheiber panel. (The generator answers an RTR for its state frame, see above, so a later version can close this gap once the reply during a run is confirmed.) `scripts/deploy_cerbo.sh` refuses to deploy while a run is active (`--allow-generator-run` overrides). A Cerbo reboot restarts the manager too, which forgets `ManualStart`; an automatic condition is held the same way.

## Safety boundary

The live-tested production transmit surface is intentionally narrow:

```text
02460B88#01
02460B88#02
```

The bridge does not transmit source-selection requests, does not replay unresolved companion frames, and does not retry START/STOP automatically. Existing generator hardware protections remain authoritative. Live success on one installation is not an OEM protocol specification.
