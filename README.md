# elkbench: Elektron hardware tests as one local MCP server

elkbench gives every AI agent session on a PC (any MCP client: Claude Code, or another LLM's
agent) the same small set of tools for testing
Elektron units (Analog Rytm MKII, Analog Four MKII, Digitone, and Digitakt, which is untested on
hardware) and their emulators: claim a unit,
run a test plan, flash an OS, take screenshots, record and check USB audio, and take or restore
an Overbridge Total Recall image. It enforces the rules that keep several sessions from
tripping over each other or over the person at the unit: one owner per unit, emulator first,
and a hardware run only after the person says go.

Stdlib Python, Windows and Linux (see Install). Bundled here: `elklock\` (per-unit claims, plus a hook and a
desktop pane for Claude Code), `audio\` (USB audio recording and checks) and `obtr.py` (Total Recall through
the Overbridge Engine).

## Shape
- **One daemon per PC** (`daemon.py`): owns the units' MIDI ports, ASIO and the Overbridge
  Engine connection, one user per port at a time. It listens on 127.0.0.1 (port and secret in
  `%LOCALAPPDATA%\elkbench\daemon.json`), holds `daemon.lock` so a second copy exits, restarts
  itself for newer code on disk (`daemon.py`, `batch.py`, `plancheck.py`, `handover.py`, `secondtry.py`, `plansections.py`, `flashsettle.py`, `elklock.py`) only once elklock has
  every unit free (no claim, queued claim or listening test), no go is open and nothing of its own
  is going (run, approval, emulator, another call), so sessions land elkbench code without
  checking claims; code that does not import stays unused (`status` says why), and it exits after
  30 min idle.
- **One launcher per session** (`launcher.py`): the MCP stdio server the client starts. It
  forwards each call with the session id and the pid of the client process (a claim ends when
  that process exits), and starts the daemon when none runs. A client sets them with
  `ELKBENCH_SESSION_ID` and `ELKBENCH_CLIENT_PID` in the server's environment; Claude Code needs
  nothing (its `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`, else the nearest `claude*` ancestor).
  Without either, the session is `mcp-<launcher pid>` and its claims end by release, idle or
  max time only.
- It **wraps** analogrun.py / testplan.py (analoghealth), elkflash, the audio scripts in
  `audio\` and obtr.py; it does not change them. Claims go through elklock with the session's
  own identity, so the elklock pane and the Bash hook (kept as a backstop) see the same claim.

## Configuration
Nothing about a folder layout is built in. `%LOCALAPPDATA%\elkbench\config.toml` (or
`ELKBENCH_CONFIG`) names the tools (analoghealth, elkflash, the emulators, a Python for the
audio checks), where each unit's evidence and reference screens go, which OS files count as
stock, and the person named in the approval dialog. Every key is optional: a tool left out is
off and its MCP tools say which key to set; evidence defaults to `Documents\elkbench\<unit>\runs`.
See `config.example.toml`.

A unit reached through a MIDI host (Sidecar, for example) has the host's port name, not its own.
Direct USB is the default; a run through the host says so explicitly with `ELKBENCH_<UNIT>_PORT`
in the environment (`ELKBENCH_RYTM_PORT=Sidecar | Expander (Pi)`). The daemon reads it when it
starts, so start the daemon with it for those runs, and without it again for direct ones (check
`status` first: never restart it under someone's run). `port` in `[units.<unit>]` sets the same
thing permanently and is meant for a unit that is always behind a host. Hardware flashes (elkflash `--port`), steps, data, plans (analogrun
`--port`), the connected check and the release's test-slot clear and handoff snapshot all use it;
elklock reads the same setting and its `release` takes `--port NAME` for one device. Unset, every
command is as before.

Emulator timing: `timing = "unit" | "exact" | "off"` (a `run_plan` or `emulator` argument, a plan
setting, or `[emulator]` in config.toml; unset by default) starts analog-emu with `DTEMU_TIMING` and, on
the Rytm, the Sidecar's Overbridge stream (`--usb-overbridge`), so its CPU reads like the unit's; an emulator
`run_plan` with it then reads analoghealth `stats` after boot settles and fails at 95 % or more (a margin risk
above 90 %). See [docs/emulator-timing.md](docs/emulator-timing.md).

## Tools (each answers in a few lines: `ok:`, `pass:`, `fail:`, `refused:`, `running:`, `waiting:`)
| tool | what | needs |
|---|---|---|
| claim / release | elklock claim (prints the last handoff) / release with a note | release writes the handoff note (note + runs + OS left) and a row in the unit's `test-log.md`; refuses a non-stock OS unless `accept_non_stock`. A unit this session is known to have sent nothing to (its claim tool took the claim, no step, plan, flash, data call or screenshot passed since, and elklock saw no device use of the claim) is released as found: no slot clearing, it need not be on USB, and its note says the slots were not checked; in doubt every check below stays. Where the unit's config sets `clear_at_release` (Rytm, A4, Digitone; Digitakt untested), release first backs up each project in those slots into the session's evidence folder, erases it (`data clear`, through the write policy) and lists the projects to show them empty; if it can't, the claim is kept unless `accept_slots_left` (the handoff note then says NOT EMPTY). The go request names that cleanup. A go's `drive_items` (`/~T NAME` folders or files at the Rytm's +Drive root, or `~T` items below /mods on the Rytm or the A4, which its run creates) are removed the same way at release, with all they hold, through `tools.samplegate`, and the root is listed to show them gone; if they can't be, the claim is kept unless `accept_drive_left` |
| status | this session's claims and runs, or one `run_id` | |
| emulator | start / stop / status of the emulators: one per session (`replace` on a start stops your own emulator of that unit first, refused while a run of yours uses it; stop with none of yours running says so and succeeds), headless, USB MIDI over its own TCP port (analog-emu `--usb-midi-tcp`, digiemu's `tools/usbrun.py`; analogrun, digirun and elkflash take `--port tcp:HOST:PORT`), on a fresh card copy; an analog-emu with `--din-midi-tcp`, or a digiemu whose `tools/usbrun.py` has `--din-port`, also gets its DIN MIDI on a TCP port of its own; `units.<unit>.emu_usb_midi_real = true` starts an analog-emu with `--usb-midi-real` (the firmware's own USB MIDI sender, so mods that check the sender first, such as sidecar-check record reads, are answered; refused on a build without it) | an analog-emu build with `--usb-midi-tcp`; for the Digitone a digiemu with USB MIDI |
| approve_plan | one go for a whole hardware run: plans, flashes, recall restores | each item's emulator pass (a flash item: of the file over its `over` OS, else the file this session flashed last), and each plan's start runs (built-in starts, contrasts); the person's yes in the client, or on the popup fallback (No by default, 30 min timeout) |
| approval_text | the go request approve_plan would make for the same arguments, exactly, and its `text_id`; asks nobody, and refuses now if approve_plan would. Ask once in the thread with a short request (the unit, each flash with its build and sha256, the write targets, SETTINGS changes, anything done by hand and the named gaps), with the full text at most as a linked file saved unchanged in the run folder, never printed into the chat; after the person's typed yes, approve_plan with the `text_id` and `reply` (their message's id or link) records that yes with no second request (refused if the request has changed, the text was given to another session or over 30 min ago, or `approval_fallback` is `popup`). Without `reply`, approve_plan asks as below | as approve_plan |
| check_plan | the plan checker (`plancheck.py`) on one or more hardware plans, in seconds and with no emulator: the errors approve_plan refuses on, the flags the go request shows, and whether a go would be accepted now (an emulator pass of the current steps, plans sharing a reference file). Rules and templates: [docs/testing-practices.md](docs/testing-practices.md), "Plan checker and templates", and `templates/` | an analoghealth checkout (it parses the plans) |
| unit_state | what is known about a unit without touching it, each with its age: the claim now, the last handoff note (OS, active project), the last project listing a hardware `data ls /projects` saw, and the last test-log row | nothing |
| answer_in_thread | the person's reply in the session's chat (a thread or channel) to an approval whose client prompt could not be shown | `approval_fallback` thread or both, after a fast No; the reply's id or link |
| end_go | ends a go nobody will use (the session's own or one another session left), so it stops holding off a restart for newer code; with `request`, withdraws the session's own go request still waiting; with neither, lists the open gos and waiting requests. approve_plan refuses while the session has a go open or a request waiting, so one ask cannot leave two gos | refused while the go's session has a hardware run going |
| stall_cycle | a unit elklock marks as stalled on its restart (elkflash exit 5 after a flash commit: the new OS is written, every MIDI call to it blocks): the person reads its screen and power cycles it by hand (the run waits as at a power-cycle step), `elkflash usb-cycle` watches it leave USB and come back, which clears the mark, then the readback: it answers and on which OS, a shot, and stats twice 30 s apart on an analoghealth build. A hardware `flash` that stalls runs this branch by itself (its evidence, the Kernel-PnP events and midisrv, goes to `stall-HHMMSS/` in the run folder); call it when that branch did not see the power cycle. Nothing is reflashed, and until the mark is cleared every hardware call to the unit and its release are refused. The go request names the branch once when it flashes | claim; listen_done on the person's "done" |
| listen / listen_done | a listening test: the person listens to the unit; until listen_done the claim cannot time out and nothing may drive the unit. A plan's `listen TEXT` step does the same mid-run (the run waits; `status` says so); an emulator run skips it and names it in its result, and the go request lists it as not tested in the emulator. Tried on Digitone hardware through a plan's `listen` step; not yet on Digitakt hardware | claim; listen_done: the id of the person's "finished" reply in the thread, else Claude asks them |
| hold | after a hardware run that stopped: keeps the claim up to 30 min to ask for an addition (below, "A second try, and a hold") | the claim, `second_try_on_units`; one a stop |
| cancel | ends your own hardware plan while it waits for the person at a listen, power-cycle, replug-usb or USB audio step: no later step runs (the plan's cleanup neither), no key is held and the claim stays. Refused at any other moment, so never into a step or a flash, and at a stalled flash's power cycle. The unit stays held for the person until `listen_done`, or give `cancel` the id of their message |
| handover | takes over a plan of yours that paused at an unexpected state (`status` shows `handover:`): a few `steps` at a time, each set answered with a new screenshot, or a `recover` section of the plan by name, then `action` retry, skip or end with the `cause` ([Handovers](#handovers)) | a run started with `handover: true`; on hardware the claim and a go with the handover line |
| clear_slots | between two plans of a go: copies the unit's test project slots (`clear_at_release`) to the run folder, erases them and lists them empty. Needs the claim and a `clear_slots` item for the unit in the go (`clear_slots: ["rytm"]` in `approval_text` and `approve_plan`; the go text lists it); each item clears once |
| run_plan | `analogrun --quiet run PLAN` in the background, returns a run id; its result names the run's log and screenshots. In the emulator (every unit) it reads every saved project before and after the plan and fails the run if one outside the slots the plan saves into changed | emulator: nothing (a twin with absolute paths is written for you); hardware: claim, emulator pass, approval token |
| flash | `elkflash upgrade --no-confirm --wait` in the background; its result keeps the sent, Committed and "back after" lines from elkflash's log | hardware: claim, a passing emulator flash of the same file over the same OS (`over`, else the file this session flashed last), token |
| batch | emulator only (every unit; the Digitone and Digitakt rows below give their limits): a plan or flash run `runs` times per variant (each variant names the OS it boots and its image or plan), each run on a fresh emulator of its own, `parallel` at a time (all batches on the PC share `batch_max_emulators`, default 8), round by round in an order shuffled by a reported seed. `status` gives progress, then per variant its pass count with a 95% Wilson range and Fisher's exact p against the first variant (Holm-adjusted when there are several), and the first failures. `results.jsonl`, `summary.txt` and the folders of runs that did not pass go in `batch-<run id>` in the evidence folder. Snapshots are off by default (a resumed snapshot starts every run at the same emulated moment); `snapshot` on a plan batch with `snapshot-after` takes each variant's setup snapshot once, or reuses a stored one, and every run resumes it (in one six-step plan, 89 s a run instead of 146 s). No early stop, never an emulator pass. **Gate batches** (`gate`, `plans`: up to 16 hardware plans) are the exception: each plan runs once, side by side, each on a fresh emulator of the given build (resuming its setup snapshot when it has `snapshot-after`; plans with the same setup share one), with run_plan's saved-project check, and a passing run is recorded as that plan's emulator pass, its evidence in the plan's own runs folder. A plan that names its OS (`os =`) boots that file instead, so plans on different OS files gate together. Each plan also runs from every start its go needs (the unit's built-in `dirty` and `occupied`, and the starts its contrasts name), each on a fresh emulator, and each run that passes, or stops where the plan's contrast says, is recorded. Plans and start runs whose result still stands (same steps, refs and OS files, same build booted, from a fresh emulator or a setup snapshot) are kept and not run again, unless `force` | nothing |
| steps / shot / expect_screen | analogrun `do` on the unit or emulator, into the session's evidence folder | hardware: claim; steps up to 2 min; reads run too, in the order given (`version`, `data ls PATH`, and on the Rytm and A4 `telos info`, `telos list`, `expect-mods`, `expect-status`, `expect-mods-file`, as in a plan; every mods, telos or data step that writes is refused; a read ends the runner process, so a key held before it is let go and a `capture` after it has no `send` before it); `send` only carries Elektron dumps and sidecar-check's own commands (`F0 7D 53 43 ...`) (in a plan too: an absolute path, checked and part of what an emulator pass vouches for, or a file an earlier `capture` saved); `capture NAME S [any\|none]` saves the SysEx that came back since the last `send`, written even when nothing came; with `short` (Iced-Cream/analoghealth `short-capture`) it saves the notes, CCs and NRPNs instead, as text with the NRPNs decoded, and `nrpn=CH:MSB:LSB[:VAL]` / `cc=CH:NUM[:VAL]` stop the run unless such a message came (a machine assertion for the plan checker, like `any`/`none`); with `realtime` (Iced-Cream/analoghealth `realtime-capture`) it keeps the real-time bytes too (F8 clock, FA start, FB continue, FC stop, FE, FF, one per line), `realtime=noclock` all of them but clock, and `rt=XX` (hex F8-FF, implies `short realtime`) stops the run unless that byte came (an assertion too; the plan checker refuses a bad byte or `rt=F8` with `noclock`); the ports keep real-time bytes only when a step asks; `ping` reads the unit's product and OS (on the Digitone and Digitakt both need a digirun that has them, digihealth's `runner-capture-ping`; with an older one they are refused; on the Digitone, ping ran on hardware in a flash gate; capture there, and both on the Digitakt, are untried on hardware). `bend CH VAL` (-8192..8191) and `at CH VAL` / `at CH NOTE VAL` send pitch bend and channel or polyphonic aftertouch (Rytm and A4). `spp BEATS` sends a MIDI Song Position Pointer, `F2 lsb msb`, BEATS 0..16383 MIDI beats (16th notes) (Rytm and A4, USB only: no `din`; refused on the Digitone and Digitakt, whose digirun has no spp); the steps tool and the plan checker refuse any other BEATS (one integer, `0x..` too). A trailing `din` (`send FILE din`, `capture NAME S [any\|none] din`, and on the Rytm and A4 also `cc`, `nrpn`, `note`, `bend` and `at`) sends into or listens on the unit's DIN MIDI instead of USB, each port with its own "since the last send" (Rytm and A4; Digitone and Digitakt when the configured digirun.py has `--din`, where a DIN capture should allow about 8 s, as the Digitone's DIN reply comes later than over USB; the write policy is still asked over USB): on hardware through the configured DIN interface (`[din.NAME]`, any number; the older `units.<unit>.din` counts as one) where the unit answers: the run claims every connected interface it can (elklock `din-NAME`), passes them to analogrun (`--din "A;B" --din-probe FILE`), and at the first din step analogrun sends the unit's working-kit dump request to each (analoghealth `tools/dinprobe.py`; stock answers no RPC Ping or Identity Request over DIN) and uses the first whose reply carries the unit's device byte (the kit data is dropped), so a cable can move between units with no config change and a step never goes to another unit (none answering fails the step with nothing sent over DIN); the probe runs after the plan's setup, as TSG 3 wants a ~T project active before a dump. After the run the interface the unit answered on keeps its claim until the unit's release and the others are given back; `status` shows each interface's holder and last probe, and the go request and `check_plan` show `DIN: probe answered UNIT on din-NAME at hh:mm` (the last probe; nothing is sent before the claim). The emulator's one DIN port is probed the same way, so gates run the probe; in the emulator through analog-emu's `--din-midi-tcp` or digiemu's `--din-port` (refused on a build without it). Steps, plans and batches pass analogrun (or digirun) `--din` only when a step uses it |
| (Digitone) | steps, shot and expect_screen through digihealth's `digirun.py` (`tools.digihealth`, a digihealth tree with the runner), on the unit or its emulator. Keys need a digihealth build; screens work on stock. The emulator is digiemu (`digiemu_usb.py` sets a build up once in a digiemu home, then boots a copy per session), and `flash` with `build`, or with a Digitone emulator running, upgrades it over USB with elkflash; without one, `flash target emulator` runs digiemu's `emu.fwcheck`. Plans (`unit = digitone`) run through testplan, which hands their steps to digirun in a process of its own. `send` and `save-project` ask the same local write policy (a policy can tell a Digitone session by `session.unit`; there a test project is marked by its pattern A01's name); there is no `save-kit`. Batches run on digiemu too, at most 3 at a time. Setup snapshots (`snapshot-after`) need a digiemu whose `tools/usbrun.py` has `--stdin-commands`: after the setup passes, `save` keeps the machine and its +Drive together in the digiemu home (`setup-snapshots/<key>`, at most 10, unused ones go after 7 days), and later runs, gate runs included, resume that pair instead of the settled boot. `power-cycle` steps (digiemu's power-off save), DIN steps, `clear_at_release`, the emulator runs' saved-project check and the built-in starts work as on the Rytm and A4 | hardware: claim |
| (Digitakt) | **Untested on hardware.** The Digitone's path, through digirun and digiemu: steps, shot, expect_screen, data, plans, `flash` and flash or plan batches, on the unit or in digiemu (OS 1.54; it needs a digiemu that resolves the Digitakt mk1 USB symbols, as the `elkbench-support` branch does). Every Digitakt flash sends 4 KB chunks (`--chunk-size 4096`): in digiemu an upgrade in elkflash's default 30 KB chunks stalls before the OS commits it, and 4 KB ones go through. So a Digitakt plan cannot `flash` (testplan sends the default chunks): flash with the `flash` tool, then run the plan. digihealth turns encoders on the Digitone only, so `turn` is refused; no `audio_record` (no Overbridge channel order known, and digiemu's stream was silent) and no Total Recall (obtr knows no Digitakt state types). digirun calls every session `digitone`, so a write policy marks a Digitakt test project by pattern A01 as well | hardware: claim |
| data | the data store: `ls PATH` (`/` gives the roots) and `get PATH` (one object as Transfer stores it), through analogrun or digirun `data`, into the evidence folder; `put FILE` into PATH, `clear PATH` and `roundtrip PATH [to]` through analogrun `data` on every unit (the data store RPC is the same on the Digitone, where `ls`, `get` and `clear` have run on the unit and `put` only in the emulator so far; on the Digitakt untried), so the local write policy is asked first, and a copy of what is replaced goes to the evidence folder; `text /mods/NAME` (Rytm, A4) reads a /mods file such as `.status` or `active` through modsgate `get` (elekloader's datarpc takes the route's container apart) and shows it as plain text, where `get` gives the stored TEXT object, compressed, so .status reads only in part | hardware: claim |
| audio_record / audio_check | asio_tone / asio_rec into the evidence folder / audiocheck verdict | record: claim; check: offline |
| recall_take / recall_restore | obtr.py through the running Overbridge Engine | claims on every configured unit (the Engine is shared); restore also a token: for the image (sha256), or, in the same go as the take, `{"unit": ..., "take": NAME}` for the session folder's NAME.bin that a `recall_take` under that go writes (bound at take time; a second take under that name is refused). Never starts or restarts Overbridge |

## A second try, and a hold

Both only with `second_try_on_units = true` in config.toml; the rules are in `secondtry.py`.

**Second try.** `second_try: true` in `approval_text` and `approve_plan` adds a line to the go: a plan that
ends in FAIL may run once more under it (`run_plan` with `second_try: true`). Refused, with what differs,
unless the go is still valid, the session still holds the same claim, the plan file, references, build and
emulator pass are the same, nothing else ran on the unit since, and its OS and /mods are as the first try
found them. elkbench empties the test slots itself before it. A pass, a PASS AFTER RECOVERY and a cancelled
run get none, nor does a plan that uploads to the +Drive or has flashed. The first FAIL stays on record: the
second result reads PASS ON THE SECOND TRY or FAIL ON THE SECOND TRY TOO, with the first one's type and run.

**Flashes under such a go.** By what the flash's messages prove:

| the flash | then |
| --- | --- |
| provably sent nothing | one more try (`flash` or `run_plan` with `second_try: true`) |
| sent whole, the flashed OS answers late | passes (`late_flash_passes`), and a plan's steps go on |
| sent whole, no OS after the wait | the run waits for a power cycle by hand (`listen_done`, or `cancel`), watched on USB where the unit is on USB; its OS is read twice, and only the flashed one lets the run go on |
| anything else (stopped upload, another OS, no proof) | the run ends |
| stalled on its restart | its stall branch, as before |

A plan with power-cycle, replug, USB audio or mods steps stays failed after a late flash.

**Hold.** After a run that failed or was cancelled, `hold` keeps the claim for up to 30 minutes (never past
the claim's own max time), so that `approval_text` and `approve_plan` can ask for an addition on that unit:
a go of its own, which does not reopen used items. The yes ends the hold. So do a queued `claim --wait`, an
emulator call and the end of the time: the unit is then released, slots emptied, with a note of its true
state. One hold a stop; none while the person listens or the unit is marked stalled.

## Handovers
A plan stops at its first failure. With a handover it pauses there instead: the runner lets go of every
key, saves a screenshot and the failure's type, closes the port and waits, and the session that started
the run looks, sends a few steps by hand and lets the plan go on (`handover.py`; the runner's side is
analoghealth's `tools/runpause.py`). Off unless asked for:

- in the emulator, with `run_plan` `handover: true`;
- on a unit, with `handover_on_units = true` in config.toml and a go whose text has the handover line
  (`handover: true` in `approval_text` and `approve_plan`). Any other unit run stops as before.

**Who acts.** By the failure's type (`failtypes.py`): a read that got no answer is repeated once by the
runner itself on a port opened again; what needs hands on the unit stops the run; the rest, unknown
failures too, goes to the session. A failed flash never pauses.

**Limits.** 15 minutes a handover and 3 a run, kept by the runner, so they hold without the daemon too.
Reads always; keys, encoder turns and lines of the plan itself only after the write policy has called the
stored kit 1 of the active project a test project (its `describe_active` answers `a test project`), read
again before each set of steps. No flash, no dump sent, and the GLOBAL key only as the plan has it. After a
missed key the CPU is read first: 98 % or more ends the run, and a build that gives no stats leaves reads
only. elkbench cannot tell what a key does on the screen shown: that no key changes a setting or loads
another project is the session's to see to.

**Going on.** `retry` (from the plan's setup when the section wrote to a slot), `skip` or `end`, each with
the cause. The next section's first `expect-screen` has to match before the plan goes on; a section without
one is named in the result. A plan run in parts (power cycles, mods steps) goes on within its part.

**Verdict.** PASS AFTER RECOVERY at best: the run ends as `recovered:`, `summary.json` keeps `pass` false,
and no gate, start or go counts it. A failed check of what the plan tests (any check outside its setup) stays
FAIL whatever is recovered, and so does a skipped section. The cause and every step sent are in the
result, the job record, the call log and the test log. The same recovery in two runs of one build is
reported as a finding about the build.

The Digitone's and Digitakt's runner has no pause: their plans stop at the first failure.

## Optional plan sections
A section's name may say what the run does with it (`plansections.py`; the runner's side is analoghealth's
`tools/runsections.py`). A plan that uses one says `format = 2`, so that an elkbench without these rules
refuses it. Rytm and A4 only; `check_plan` explains every refusal. Off on units unless config.toml has
`plan_sections_on_units = true`; the emulator may always use them.

| section | runs | may hold |
| --- | --- | --- |
| `[independent NAME]` | in its place. A failure there is recorded, every key is let go and the run goes on; the plan still ends in FAIL. No handover | looks, reads, audio, keys but not GLOBAL, YES or RECORD. No write, load, flash or setup |
| `[always NAME]` | at the end, after a pass or a failure | a first `expect-screen`, `say cleans: WHAT`, keys, turns, values, `mods-remove`, `mods-active restore`, taking telos items away. No flash, save, SETTINGS or step for the person |
| `[recover NAME]` | never by itself: in a handover, `handover` with `recover: "NAME"` sends its steps | what a handover's steps may hold: a save or GLOBAL only as the plan itself has that line |

In the file they come in this order: the plan's own and independent sections, always and recover, `[on fail]`.

- **After an independent failure** the run goes on only if the unit answers, the failure needs nobody's hands and
  the CPU is known and under 98 % after a missed key. The next section has to start with an `expect-screen`; if
  that fails, the run stops there. That its keys change nothing later sections need is the plan's word (flagged).
- **A cleanup starts** only on its own first screen, with a test project read as active, the claim held, the unit
  answering and the CPU under 98 %; not after a failed flash, a failure that needs hands, or a cancel. Skipped, the
  result says why and what may have been left on. It runs after the `[on fail]` readouts. A cleanup that failed, or
  was skipped in a run without another failure, makes the run FAIL; a clean one never improves a result.
- **A key such as RECORD is a toggle**: let the first `expect-screen` show the thing still on, or the cleanup turns
  it on.
- **The go** lists every always section with what it sends, and every recover section with the emulator run that has
  sent it, or that none has. A second try is refused after a cleanup that failed.

- **The cleanup after a failure**: an emulator pass shows it after a pass only. `run_plan` with `fail_on_purpose:
  "NAME"` (emulator only) counts that section as failed once its steps passed; pick the one that leaves the thing on.
  Such a run is a FAIL and no emulator pass. When nothing else failed and every always section ran clean, the go says
  so; if not, it says `NOT SHOWN IN THE EMULATOR`. The last such run counts. That is information: the go is not refused for it.

## Practices
How to run hardware tests safely, what elkbench enforces and what is left to the session:
[docs/testing-practices.md](docs/testing-practices.md). An example write policy that keeps
tests away from the owner's own projects (a `~T` name prefix, reserved slots 121-128) is in
`examples/write-policy/`.

## Rules it enforces
- **Stuck MIDI**: a hardware run or flash starts with a warning for each other MIDI program
  running (Transfer and the Overbridge Engine by default; `midi_clients` in config.toml), and
  its log records midisrv's pid and start time, noting a restart since the last hardware run.
  A flash job that has not ended after 600 s (900 s on an emulator) is killed with the
  processes it started, so its port lock frees. elkflash and analogrun put their own time
  limit on every winmm call; this is the backstop.
- **Claim**: every hardware call checks elklock (`mine` for this session) first; it never breaks
  a claim. Emulator and offline calls need none.
- **A flash that did not end cleanly** (`flashsettle.py`): when the file was sent and committed but
  its OS is not confirmed, elkbench waits for the restart and reads the OS again, after a bare
  flash and after a plan's. It goes on until 240 s after the commit (180 s on an emulator; at
  least 60 s more), watching only whether the USB device is there, with no MIDI port open. The
  flashed OS, when its version differs from the one before, ends the wait as soon as two reads 8 s
  apart agree. Any other answer counts only when read twice at the end of the wait: a unit can
  answer with its old OS while it still writes the new one. A `flash result:` line says which it
  is: nothing sent (only with proof), sent and the OS known or still unknown, or stalled (exit 5,
  see `stall_cycle`), and what that rests on; a restart that was missed is named. A bare flash
  passes only when the flashed OS was read this way, a plan's flash stays failed with its OS on
  record, neither records an emulator pass, and nothing is flashed again. Without an answer the OS
  stays unknown until a later `ping` or `version` step of the same claim reads it. Nothing is read
  by itself after a stall, a stopped upload or a stuck MIDI port. An OS read gives the version, not
  the file: it can't tell two builds of the same version apart.
- **Write policy**: writes on a unit go through analogrun, so a local write policy installed
  for analoghealth (its `writepolicy.py`) applies to them; with `require_write_policy = true`
  hardware tools refuse while none is installed. Evidence goes to the unit's
  evidence folder, in `mcp-<date>-<session>`.
- **Emulator first**: an emulator pass is recorded (in `emulator-passes.json`) only for a
  passing run without `record_refs`; it is keyed by unit, steps, reference screens (sha256),
  the OS file it flashes and the OS it runs on (`os = FILE`, sha256), so a changed plan, ref or
  build needs a new emulator pass. A plan with `os =` runs only on an emulator booted on that
  file, and on hardware is refused when this session left another OS on the unit; a flash
  plan must name it (the plan checker refuses one without). A flash's own pass is keyed by the
  file and the OS the emulator ran before it, so the hardware `flash` (and each `flashes` item
  of a go) names the OS on the unit with `over`, or uses the file this session flashed last.
  Passes recorded before the key named the OS still count where the build they booted was
  that OS (a plan pass records it; a Digitone/Digitakt firmware check counts over any OS). The plan's
  own `emulator-run` gate (testplan.py) still applies to flash plans. A pass also records the
  build the emulator booted and how the run started (a fresh emulator, a setup snapshot, or the
  session's emulator as earlier calls left it); the go request shows the start.
- **`power-cycle`**: a plan step on a line of its own (Rytm, A4 and Digitone). In the emulator,
  the plan's emulator starts with analog-emu's `--power-off`; at the step elkbench sends it
  `quit`, so the OS runs its power-fail save and the card image is written, checks the emulator's
  log for the save, and cold-boots it on that card and flash (without the setup snapshot it may
  have resumed). On the Digitone, digiemu's usbrun starts with `--power-off`; at the step
  elkbench sends it `power-off`, its supply is cut and the OS runs its own power-off save to the
  card, and digiemu boots the same OS again on that card, on the same port (about a minute);
  elkbench waits for the save line, the boot and the OS's answer. On the unit the run waits at the step, as at a `listen` step, until the person has
  power cycled it by hand and said so (`listen_done`); the go request lists each one. elkbench
  runs the plan in parts between the power cycles, each with its own run folder, and the pass
  is keyed by the plan as written. Each power cycle needs a machine assertion after it (the
  readback of what it had to keep), and a plan with one cannot flash, put it in a `(hardware)`
  section or in the setup (`snapshot-after`). Batches do not power cycle yet: the plan's own
  pass comes from `run_plan`, and a gate batch runs only its start runs (the runs from the
  starts its go needs), each up to its first power cycle, so every one of them must stop, as a
  contrast says, in a section before that power cycle. A counting batch refuses such a plan.
  When the plan reads back state that earlier plans set on the same emulator, start that
  emulator with `power_off` (emulator tool) and run the plan without `build`. The analog-emu
  build needs `--power-off` (its `--help` does not list it; elkbench looks for its power-off log
  line in the binary); digiemu needs a `tools/usbrun.py` with `--power-off`.
- **`replug-usb`**: a plan step on a line of its own (Rytm and A4): the person unplugs the unit's
  USB cable and plugs it in again, the unit left switched on. elkbench splits the plan there as at
  a `power-cycle`: on the unit the part before ends (its runner exits, so the MIDI port is
  closed), the run waits for `listen_done` ("USB replug: done?"), then pings the unit's port with
  a fresh runner for up to 90 s before the next part. In the emulator (no USB detach) the next
  part reconnects to the same emulator, not restarted; run results and the go request name the
  step "not tested in the emulator". Each replug needs a machine assertion after it (`ping`,
  `expect-screen`; a `try` does not count), and a plan with one cannot flash or put it in a
  `(hardware)` section or the setup.
- **`runtime-start SCRIPT [ARGS]` ... `runtime-wait SECS`**: plan steps on lines of their own,
  **emulator only** (Rytm and A4 analog-emu; `emuruntime.py`). For a mod that talks to a host over
  USB MIDI (the expander link, SysEx `F0 7D 45 58`): elkbench puts a proxy on the session
  emulator's TCP port and runs SCRIPT (a `.py` file in the plan's folder or below it) with
  `--port tcp:127.0.0.1:P` (its side of the proxy) and `--out FOLDER` (`runtime-<name>-<time>` in
  the session's emulator folder) plus ARGS. The box's SysEx with that head goes to the script;
  everything else, and the plan's next parts, go to analogrun through the proxy's other side
  (whole messages each way, never interleaved). `runtime-wait SECS` (1-600) waits for the script:
  exit 0 passes (a machine assertion), any other exit or no end within SECS fails; the proxy
  then closes and later parts reach the emulator directly. The script's sha256 is part of the
  plan's pass key. Each start needs its wait, with no power cycle, replug or mods step between;
  not in the setup or a `(hardware)` section; a batch runs only start runs before them (run_plan target emulator
  with build). A hardware go, run_plan target hardware and the hardware stage list refuse a plan
  that has them: what only a runtime proves is a named gap on the unit. The units' send filter
  and write policy are not changed: the script only ever reaches the emulator's own port.
- **`usb-audio play SECS`**: a plan step on a line of its own (Rytm, SECS 1-600): a computer plays
  SECS s of audio to the Rytm's class-compliant USB audio device ("Speakers": USB CONFIG = USB
  AUDIO/MIDI, interface 1 alternate setting 1, OUT 0x03 with feedback 0x82), then closes it
  (alternate setting 0). The plan switches USB CONFIG itself, with keys, as on the unit. elkbench
  splits the plan there as at a `replug-usb`. In the emulator, analog-emu (branch `usb-audio-host`)
  starts with `--usb-audio-idle --stdin-commands`; its simulated host follows the menu's switch
  (it enumerates again when the OS stops the controller, and takes the class-compliant path for
  1935:1048), and the step sends `usb-audio play SECS` on its stdin: the host selects the audio
  alternate settings, streams silence at 48 kHz and reads the feedback for SECS s of emulated
  time, then selects alternate setting 0; the step fails unless the log says it streamed and
  stopped. On the unit the run waits for `listen_done` ("USB audio play: done?") after the person
  has played audio from the computer. Not in a `(hardware)` section or the setup; batches refuse
  it. The emulator tool's `usb_audio` starts an emulator whose USB CONFIG becomes USB AUDIO/MIDI
  at 9 s (`--usb-audio`) and plays from then on, for checks outside plans.
- **`wait N audio`**: a wait that only lets the unit make sound (a recording, a tone, a pause to
  hear something). The runner waits N s on the unit; every emulator twin (run_plan, batch)
  waits 0.5 s instead, as the emulator makes no voice sound. The pass is keyed by the plan as
  written, and run results and the go request list each shortened wait.
- **One go per run**: `approve_plan` asks the person in the client (MCP elicitation: the
  launcher sends `elicitation/create` and relays the answer as the daemon's `answer` method),
  and falls back when the client cannot show it: an error, or a No or cancel within 2 s (a
  remote session such as Claude Code's Remote Control declines in about 40 ms without showing anything; `clients.jsonl` logs
  each answer and how fast it came). A client without elicitation gets the popup on the PC. After
  a fast No, `approval_fallback` in config.toml picks the route: `popup` (the default), `thread`
  (the session posts the request in the chat it reports to and passes the person's reply on with
  `answer_in_thread`, with the reply's id or link, kept in the log; no answer in 30 min is a No)
  or `both` (the first answer counts). The thread route is weaker than the popup, since the
  daemon cannot tell who wrote the reply. Tokens exist only in the daemon's memory, are bound to the session, cover the
  listed items once each and expire after 2 h. Guard rail, not security: every session runs as
  the same Windows user, and a fake launcher could relay a yes; only the popup is out of a
  session's reach. `clients.jsonl` records which clients can ask.
- **Listening tests**: while the person listens (elklock `listen` ... `heard`), every hardware
  call to that unit is refused, the elklock hook denies device commands, release waits, and
  the claim cannot end by idle or max time. Only the person ends it: `listen_done` with their
  thread reply's id, or their answer to the prompt; the hook denies `elklock heard` from a session.
- **Back to the emulator gives the unit back**: an emulator call (target emulator, or starting
  an emulator) from a session that holds units releases them first, with a handoff note,
  unless one of its hardware runs is going or the person is listening. Claim again for the next
  hardware run: emulator work comes first, then the claim.
- **Ask first, claim after the yes**: approve_plan refuses while the session holds a unit idle
  (no hardware run of its own going, nobody listening), so no unit sits blocked while the
  person decides. The go lasts 2 h; the session claims (queueing if need be) after the yes and
  checks the unit's state before writing. A claim that ends by itself records the OS and the
  screen in its handoff note.
- **Flash plans on hardware**: run_plan writes a hardware twin with `emulator-run =` the
  recorded emulator pass, so testplan's flash gate passes without editing the plan; a pass
  whose OS file differs is refused before the person is asked.
- **Cached flash gates** (fixed plans, F3a): a flash between two fixed OS files of a unit (its
  `stock` and `rest` files), whether a plan's `flash =` or a bare flash, is also recorded under
  a cached key when it passed on a fresh emulator booted on the old OS, on a fresh copy of the
  configured `emu_card`, with nothing run before it (run_plan with `build`, flash on such an
  emulator, or a gate batch). That pass stores what it ran on: the analog-emu binary, elkflash
  (its package's .py files) and the card, by sha256, and `FLASH_GATE` (raised only when the
  flash or boot check code changes). It counts while all four are the same. The go request
  says for each such flash `gate: cached pass RUN (date), key matches` or `gate: gated in this
  run's order (why not cached)`. A cached pass counts at a run's first flash and after plans
  that put back what they change for the next boot (`plancheck.boot_state`: `mods-active`
  until `mods-active restore`, `mods-put "~T X"` until `mods-remove "~T X"`, and `say
  settings-changed: WHAT` until `say settings-back`); after a plan that leaves any of it
  changed, the flash's own emulator pass must have run after that plan, or the go is refused.
  A gate batch reruns a fixed flash plan whose cached pass no longer counts. Fixed plans are
  ordinary plan files kept wherever the PC keeps them; tests name them instead of copying them.
- **Stock or rest OS last**: release asks for it; a hardware flash records stock or not by sha256
  against the unit's `stock` files. A unit's `rest` files (config.toml, empty by default) are
  other OSes release accepts, such as the Rytm's base build for Drive Loader tests; the handoff
  note says "rest OS" for them. `stock` keeps its meaning, so key and stats steps after a rest
  OS flash are allowed.
- **Drive Loader steps** (`modsteps.py`, Rytm and A4, needs `tools.modsgate`; the A4 loader keeps
  /mods in its own sector store behind the same route, and modsgate gets `--unit a4` so the write
  policy's manifest is the A4 claim's; a mods-put file may be up to 4 MB on the Rytm (under the loader's live stage, decided 2026-11-22), up to the
  37.7 MB mods area on the A4): `mods-put "~T NAME"
  FILE...` (makes the ~T folder below /mods, uploads the files; release removes them from the
  claim's /mods manifest; with `--new` after the folder, the folder must not be there and no mkdir
  is sent, so the upload into a missing folder is what runs; with `--pending` after the folder, each file must already be listed with no `NAME.new` beside it, the route must keep the upload as `NAME.new` for the next boot (drive-loader-ar2 0.12, a file in use: modsgate exits 0 on a 0.12 pin, or 2 with the route's `pending restart:` note on an older one) and both are listed after; the plain form saves in place or fails: a file in use, named by a .status `payload` line, is refused before the upload, and an upload kept as `.new` fails the step, pointing to `--pending`; decided 2026-11-22), `mods-active PATH...|none|restore` (the first one in a session saves
  /mods/active to the evidence folder; `restore` or release writes it back and reads it back byte
  for byte), `expect-mods N loaded [ID...]` (reads /mods/.status: exactly N `loaded` records,
  the IDs among them, no `skipped:` line, a `boot:` line; a machine assertion; only `ID STATE CODE ARG [DETAIL]` lines are records, so the header, `boot:`, `store:`, `site` lines, 0.12's `payloads:`/`updates at boot:`/`payload`/`pending` lines and lines a later loader adds are not; a failure shows the whole .status), `expect-status TEXT...` (reads /mods/.status: each TEXT is a plain, case-sensitive substring of one of its lines, quoted when it has spaces, e.g. `expect-status "updates at boot: 1 applied"`; a machine assertion; a failure shows the whole .status), `mods-remove
  "~T NAME"` (removes a ~T folder a mods-put made and the files in it, each through the write
  policy, then lists /mods to show it gone: the last plan on the base runs it before the stock
  flash, so stock never boots with a run's .elemod on /mods), `mods-clear-refused "~T NAME" FILE`
  (a USB delete, a Data RPC Clear through modsgate rm, of a file in use that a mods-put made:
  passes only when the unit refuses it as in use, the file is listed at the same size after and
  its `payload` line is still in /mods/.status; a file with no payload line gets no Clear; a
  machine assertion; decided 2026-11-22), `mods-plant-armed` (uploads /mods/.armed, the loader's crash
  flag, through modsgate's `plant-armed`, which asks the write policy first (.armed keeps its own path rule
  and stays out of the claim's manifest), then lists /mods to show it there; a policy refusal, or a route that
  refuses it, fails the step: only a loader built with `-DDL_TEST_ARMED` takes .armed, which today is the
  DLB2-era drive-loader 0.1 run build, since no upstream route.c has that #ifdef; the next boot with mods
  skips them once and deletes .armed, and a boot with mods deletes it itself about 10 s in, so plant it later
  than that; the checker flags a plant with no `power-cycle` after it in the plan, and the go names it;
  release does not remove it; after a power cycle that follows a plant, where the boot skips the mods and
  `expect-mods` would fail by design, an `expect-status` (the skip line) also counts as the check the
  checker wants before key steps), `expect-mods-file PATH... | not=PATH...` (a fresh listing of /mods and of each
  folder on the way, a folder listed only when its parent lists it: each PATH below /mods is listed, a file, or
  a folder with a trailing `/`, 3 folders deep at most; `not=PATH`: nothing of that name, in any case, file or
  folder, is listed there; any listing it needs that cannot be read or holds 254+ rows, where it may be cut,
  fails the step in either form; a machine assertion, read only. Dot files: only a DL_TEST_ARMED 0.1 route
  lists them, later ones list only .build, .status and .store, so `not=PATH` with a dot name anywhere on it passes only after a listing in
  the session has shown a dot file (a mods-plant-armed, or `expect-mods-file .NAME`), and the checker refuses
  it with no such step earlier in the plan). They run through
  modsgate and the write policy, on the unit under the claim or on the session's emulator (with
  a scratch lock folder, so emulator writes never enter the unit claim's manifest). elkbench
  runs the plan in parts around them, as around a `power-cycle`, also after a setup snapshot
  (`snapshot-after`, which they may not be inside: the steps after it run in parts whether the
  snapshot is resumed or taken now; fixed 2026-11-23); a plan with them flashes
  nothing (reboot with the base flashed over itself in a plan of its own, or a `power-cycle`).
  The uploaded files' sha256s are part of the pass key, and the go request lists each file,
  each step and the /mods/active backup. The plan checker refuses mods steps after a stock
  flash, a malformed one, and a key step after a power cycle that loads a new active without
  an `expect-mods` before it, and a `mods-remove` of a folder the active still names; it flags a
  `mods-active` with no reboot in the plan and a `mods-put` with no `mods-remove` after it. The
  /mods/active a session saved is kept per target, so an emulator run's backup is never written
  to the unit. Batches run such a plan's start runs that stop before its first mods step; the
  others run with `run_plan target emulator start=START` (with `build`: a fresh emulator builds
  the start, then the plan; without: the next plan of a sequence, such as M1, the base over
  itself, M2, on the emulator that start run left), each recorded as that start's run.
- **TELOS on the Drive Loader** (Rytm and A4 plans; `telos OP ...`, modsteps.py): TELOS's SysEx
  transfer through modsgate's `telos` op, each step passing only on the expected status
  (`expect=STATUS`, OK by default): `telos info`, `telos list [has=NAME] [not=NAME] [entry=NAME:FLAGS:STATE:CODE]`,
  `telos put FILE [on]`, `telos set NAME on|off`, `telos delete NAME`, `telos abort FILE`, `telos format`,
  `telos restart [back=S]` and `telos read NAME [save FILE]` (READ, protocol 2: one file by name,
  `.build`, `.status`, `.store`, `.units`, `active` or a listed entry, any name since it only reads,
  into the evidence folder as FILE, a bare file name, or `telos-read-NAME-HHMMSS.bin`; its sha256 is in
  the step's output; `expect=NOT_FOUND` passes on a name that is not there). put, set, delete and abort
  take only the run's own `~T ` .elemod names.
- **Protocol 2: loaders without a /mods route** (drive-loader-ar2 0.21, drive-loader-a4mk2 0.9;
  decided 2026-12-16): TELOS INFO says `protocol=2` and READ is the only way to read /mods. Every
  mods step asks INFO first, afresh (a flash, a restart or a migration changes the loader); on
  protocol 2 or later: `expect-mods` and `expect-status` READ /mods/.status; `expect-mods-file NAME`
  checks a top-level name against the TELOS list (`.build`, `.status`, `.store`, `.units` and `active`
  by READ) and fails a path with folders (the library is flat) or a name neither can show (another dot
  file, a `.new` file, a name over 31 bytes), so a `not=` never passes unlooked; `mods-backup` READs the loader's own
  files and every listed entry and says PARTIAL in its output and INDEX.tsv (no pointer folders,
  `.new` files or names over 31 bytes); `telos restart` proves the reboot by reading /mods/.status
  again; `data text /mods/NAME` reads by READ. A `telos put` records the name in the claim's /mods
  manifest before BEGIN (modsgate asks the write policy's `mods_authorize`), and `telos put/set/format`
  save /mods/active by READ with which entries were on. TELOS has no raw write of active, so
  `mods-active restore` and release set the `~T` entries back by SET (the owner's are never set) and
  READ active back: byte for byte, or the same mod lines in the same order (said so), else the claim
  is kept. At release the claim's manifest names go by TELOS DELETE (an entry still in active is set
  off first) and the TELOS list, trusted below 254 entries, shows them gone; a route-era `~T` folder
  in the manifest has its files deleted by name but cannot be shown gone, so the claim is kept and
  release says why. `mods-put`, `mods-remove`, `mods-active PATH|none`, `mods-clear-refused` and
  `mods-plant-armed` fail on protocol 2, naming the telos step to use. On protocol 1, or a loader
  that does not answer INFO at all (modsgate's NOREPLY: stock, or a loader before TELOS), every step
  runs over the route as before; an INFO answered but not OK (BUSY past the wait) or a port that
  failed leaves the protocol unknown, so the step fails and release keeps the claim.
- **Protocol 3: folders, pointers and long names** (drive-loader-ar2 0.24, drive-loader-a4mk2 0.11;
  modsgate with the owner-mods-clear companion patch): `telos info protocol=3`, `telos tree`,
  `telos entries2`, `telos mkdir/link/unlink` (`~T ` paths only), `~T ` names up to 63 bytes on
  put/read/delete/set, `telos read NAME match=FILE|saved:NAME`, `telos store-send saved:NAME` (only
  bytes this run read from this unit; release drops a `.store.new` left) or `junk FILE expect=BAD`,
  and `telos backup-restore-t`; syntax in modsteps.py. A plan with any of them needs an earlier
  `telos info protocol=3`; each asks INFO first and fails below 3. Each adds its own words to its
  line of the go request.
- **TELOS evidence, and stock after the run** (decided 2026-12-21, after T735): modsgate asks INFO at
  each `telos put` and records the name in the claim's manifest on protocol 2 and 3 alike. Every
  hardware TELOS call through modsgate (plan steps, owner-mods clear and put-back) is evidence:
  INFO's protocol is kept as the unit's last hardware INFO (run start's too); a put, abort or
  store-send is a write to its name (`put --as .store` and every store-send, OK or not, to
  `.store.new`); DELETE or READ answered OK/NOT_FOUND and a whole TELOS list (OK, not `--short`,
  under 254 entries) say whether a name is there. Release credits a manifest name or a pending
  `.store.new` that the latest such call after its last write showed gone, and does not DELETE it
  (on a loader too). Emulator calls are never evidence. A hardware flash onto stock (`run_plan` of
  a plan that flashes, or `flash`) is refused while a manifest name, a `.store.new` after an OK
  store-send, a /mods folder with no mods-remove record, or a saved `/mods/active` not yet written
  back is not shown gone or put back: stock has no TELOS and
  no /mods route. On stock, release asks the unit nothing about them: it judges each by that
  evidence, names what is not shown gone, and keeps the claim. `accept_stock_cleared` (on `run_plan`,
  `flash` and `release`) is the owner's choice to go on: it waives the proof, it does not clear the
  +Drive, and the note and test-log row name what was not shown gone.
- **`owner-mods = clear-for-run`** (a hardware plan's setting, Rytm and A4 on a protocol-3 loader;
  ownerclear.py): the run starts from an empty owner store. The go is refused unless the unit's last
  INFO on hardware and the emulator pass both said protocol 3 or later, and no earlier clear is still
  pending; the go request says what is backed up, deleted and restored. At run start, before any
  write, the clear stage refuses on protocol < 3 or a pending `.store.new`/`.units.new`, then backs
  up every non-`~T` entry (ENTRY2), `/mods/active`, `.store`, `.units` and `.tree` into the run
  folder's `owner-backup/` (size and listed CRC-32 checked, sha256 manifest fsynced first), switches
  the owner's mods off, restarts, DELETEs each and lists none left.
  **Go scope** (decided 2026-12-20): the clear is once per go and unit. The go's first plan of the
  unit that carries the setting clears; every later plan of the unit carries it too and finds the
  store cleared (it checks no owner entry is listed and writes nothing more); the run's `~T` items
  stay exactly as the plans leave them, across the hand steps between plans too. The go's last such
  plan ends with the step `owner-mods put-back` (its last step line; refused anywhere else, and in a
  plan without the setting): it writes the run's `~T` `/mods/active` back first, then puts the
  owner's store back from the manifest alone in telos_unit.restore's order (every `~T` entry still on
  switched off), restarts and compares files, `.tree`, active order, `.store` fields per mod and
  `.units`; a difference fails the step and keeps the claim (no accept waives it). So the owner
  put-back runs after the `~T` active is back, and the active order and `.store` fit it reads back
  are the owner's alone; release then deletes the `~T` names. `mods-active restore` writes the `~T`
  active only. A failed or stopped plan leaves the store cleared: release puts it back (after its
  own `~T` cleanup: `/mods/active` written back, test slots, +Drive items, a pending `.store.new`
  dropped, then the owner's store). Only the loader it was cleared on can, so a hardware flash of the
  unit (`flash`, or a plan that flashes) is refused while the store is cleared: after a failed plan,
  release first (`accept_non_stock`, the loader still on), then claim again for the stock flash. The
  go request prints the full OWNER MODS line on the plan that clears, a short one on the others. The go and check_plan refuse a plan of the unit between the
  clear and the put-back that does not carry the setting (a flash included: a stock flash would
  leave no loader to put the store back with), a second clear after the put-back, and a go that
  leaves the store cleared. An empty `transfers/` folder may stay and is named. The record in
  `STATE/owner-clear/` (manifest, session, go, the plan that cleared) survives a daemon crash: claim
  and unit_state show it pending, and the next release restores from it.
  **Emulator chain**: the plans run in the go's order on one emulator, as any chain; the clear stage
  clears when this session's emulator has no pending clear and finds it cleared otherwise, and the
  pass records which (`owner_start` cleared or found, `owner_cleared_by` the plan that cleared, and
  `owner_put_back`). The go takes a pass only for its place: the first plan's pass cleared (a pass
  from before go scope counts so), every later one's ran on the store the go's first plan cleared,
  and the last plan's pass covers the put-back step (it is in the plan's key). On the unit the clear
  stage checks the same before any write: a plan whose pass found the store cleared does not clear,
  one whose pass cleared does not run on this go's cleared store, and another go's clear refuses.
  The pass key carries `owner_mods` and never the real store. Not with a flash, `snapshot-after` or
  batch.
- **A +Drive upload in the background** (Rytm and A4 plans; needs an analoghealth with
  `driveput.py`): `drive-put WAV PATH [gap=MS]` starts uploading a 16-bit 48 kHz WAV to the +Drive
  file PATH over the plan's own port (Elektron's sample-store RPC, as samplegate sends it; the write
  policy's `check_sample_path` is asked first), and the next steps run meanwhile, keys included;
  `drive-put-wait S completed|cut|error|any` waits for it and is a machine assertion. The WAV is
  given by its absolute path and is part of what a pass vouches for; the go request lists each
  upload with its target and sha256, and refuses unless the target's top folder is in `drive_items`
  (so the release removes it). The plan checker refuses a drive-put with no drive-put-wait in the
  same part (before a power-cycle, replug-usb or mods step), two at once, and one in an `[on fail]`
  section. Made for an upload in flight while a restart is confirmed (one TCP client per emulator
  port, so a second process could not upload beside the plan).
- **A TELOS READ loop in the background** (Rytm and A4 plans on a Drive Loader with TELOS protocol 2:
  drive-loader-ar2 0.21, drive-loader-a4mk2 0.9; needs an analoghealth with `telosread.py`, branch
  `telos-read-loop`): `telos-read-loop NAME [every=MS]` reads the loader's file NAME (`.build`,
  `.status`, `.store`, `.units`, `active`, or a listed `.elemod`) whole by TELOS READ, again and
  again, over the plan's own port while the next steps run, keys included: a USB client holding
  reads open while the unit saves on the MODS page. `telos-read-loop-stop [min=N] [max-gap=S]`
  stops it, reports whole reads, BUSY answers (counted, not an error), reads the file changed under
  (`.status` is live text: counted, not an error), errors and the longest gap between whole reads,
  and fails on any READ error (no reply, a status other than OK or BUSY, a wrong offset), on fewer
  than N whole reads (default 1) and on a gap over S seconds. It only reads. The runner's end stops
  a loop still running (reported, not judged). The plan checker refuses a loop with no stop in the
  same part (before a power-cycle, replug-usb or mods step), two at once, one beside a drive-put and
  one in an `[on fail]` section; the go request lists each loop.
- **No `stats` on remote-only builds**: a plan or steps call with a `stats` step is refused when
  the OS (the plan's flash, the unit's last flash or the emulator's build) is one of the unit's
  `no_stats` files.
- **Plan checker**: approve_plan refuses a hardware plan with no start check (an `expect-screen`
  in its first section, before anything is written), a section that doesn't say what it proves
  (`say proves setup|set-and-kept|works|evidence: how`), a `set-and-kept` or `works` section
  with no machine assertion, a `listen` without `allowed:` and `needs:` or without a screen check
  before it, key or read steps after a stock flash, anything but NO after a `save-before-load`
  check, an `[on fail]` section (read-only steps run only after a failure) that is not last or
  holds anything else, a step after `tap-noreply` other than `try`, `say`, `wait` or `listen` before
  the next `power-cycle` or `replug-usb` (`tap-noreply KEY [MS]`: a key expected to stop the firmware;
  `try ping|dump|peek-set|stats|shot ...`: a readout that logs "no answer" instead of failing, never a
  machine assertion; both Rytm and A4 only), and plans in one go that compare the same
  reference file. `check_plan` gives the same answer before any emulator time.
- **Messy starts and contrast runs**: a hardware plan's go also needs a run from each built-in
  start its unit has among `dirty` and `occupied` (`starts/<unit>/`: the Rytm MKII, A4 MKII and Digitone, not yet the Digitakt; not for
  a plan that flashes; `testslot-cleared` instead of `occupied` where the unit sets
  `clear_at_release`, since its release always leaves that state), and
  from each start its `say contrast START: why` lines name. Each run passes, or stops in the
  section whose contrast names its start (a check seen to fail). A gate batch runs them all, a
  built-in start built once per build as a snapshot. A pass on the session's emulator records what
  ran on it before (the go request lists it), and is not recorded after an ungated write (an
  emulator-only plan that writes, a `steps` or `data` write). See
  [docs/testing-practices.md](docs/testing-practices.md), "Messy starts and contrast runs".
- **No sleep mid-run**: while a unit is claimed or queued for, or a run, an emulator, a go or its
  dialog is going, the daemon keeps the PC from sleeping (Windows: SetThreadExecutionState;
  Linux: systemd-inhibit, when installed) and lets it sleep again once all of that is over, so
  a flash, a listening test or a remote client session isn't cut off. The display may still
  turn off. `keep_awake = false` in config.toml turns this off; `calls.jsonl` logs each change.
- **Plan format**: `format = 1` (missing counts as 1); other versions are refused.
- **Log**: every call in `%LOCALAPPDATA%\elkbench\calls.jsonl` with the session id; run output
  in `jobs\<run id>.log`.

## Install
Needs Windows or Linux (see Linux below) and Python 3.11 or newer (stdlib only; `tomllib`).
The tools it wraps are separate: an analoghealth checkout for plans, steps and screens, elkflash (a checkout, or
`pip install`ed) for flashing, an analog-emu build with `--usb-midi-tcp` for the emulators.
For the Digitone and Digitakt, digihealth (`tools.digihealth`, for digirun) and digiemu
(`tools.digiemu`) come from the `elkbench-support` branches of
[Iced-Cream/digihealth](https://github.com/Iced-Cream/digihealth/tree/elkbench-support) and
[Iced-Cream/digiemu](https://github.com/Iced-Cream/digiemu/tree/elkbench-support) until their
pull requests are merged upstream (irpina/digihealth, irpina/digiemu).
The audio scripts are bundled in `audio\` (see its README); `audio_check` needs a Python with
numpy and scipy (`tools.audio_python`), and the optional picture tools there need Pillow.
1. Clone this repo anywhere, say `C:\src\elkbench`.
2. Copy `config.example.toml` to `%LOCALAPPDATA%\elkbench\config.toml` and set the tools you
   have. Leave out the rest; their MCP tools say which key turns them on.
3. Register the MCP server in your client as a stdio server that runs
   `python C:\src\elkbench\launcher.py`. For Claude Code, for every session:
   ```
   claude mcp add --scope user elkbench -- python C:\src\elkbench\launcher.py
   ```
   Other clients: set `ELKBENCH_SESSION_ID` (unique per session) and `ELKBENCH_CLIENT_PID` in
   the server's environment if they can (see Shape); a client without MCP elicitation gets the
   approval popup on the PC.
4. Optional, Claude Code: the elklock backstop and pane (see `elklock\README.md`): in `~/.claude/settings.json`,
   ```json
   "env": {"CLAUDE_CODE_PLUGIN_DIRS": "C:/src/elkbench/elklock/elklock-pane"},
   "hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [{"type": "command",
     "command": "python C:/src/elkbench/elklock/elklock.py hook"}]}]}
   ```
5. Optional, Claude Code: a cheap test runner: copy `agents\elkbench-runner.md` to `~/.claude/agents\`. It is
   a Haiku subagent with the test tools only: it runs plans, flashes and steps and reports the
   tool lines verbatim, while the session that starts it claims, approves, releases and reads
   the results. A plan run costs it about 9k tokens. With another client, a small model with the
   same brief (the file's body) does the same job.
6. Check it: `python test_elkbench.py` (offline; see Tests).

### Linux
The same steps, with Linux paths: the config is `~/.config/elkbench/config.toml` and the state
`~/.local/state/elkbench` (elklock's locks in `~/.local/state/elklock`). Differences:
- **Audio** goes through PortAudio: `pip install sounddevice numpy` (plus scipy for
  `audio_check`). Class-compliant USB audio gives the unit's main outputs; there are no
  per-track outputs without Overbridge. `asio_loop`, `wavein_rec` and `loopback` stay Windows only.
- **Total Recall** is off: Elektron makes the Overbridge Engine for Windows and macOS only.
- **The emulators**: an analog-emu build for Linux (`rytm`, `a4`); digiemu runs directly
  (`tools.digiemu_python` is just its Python).
- **MIDI**: analoghealth and elkflash use mido / python-rtmidi there (`pip install mido
  python-rtmidi`).

Tested on Linux (WSL, 2026-10-24): the offline tests, elklock's lock tests, and a Rytm emulator
reached over TCP from Linux. Not yet tried on Linux: a unit on USB, audio from a unit. macOS
may work (the same POSIX code) but is untested.

## To do
- Make the MCP the only way in for sessions: once it covers the data store, kit dumps and
  Digitone keys and plans, the elklock Bash hook refuses raw device commands from sessions and
  points to these tools. elklock stays its own process (claims survive a daemon restart;
  `--manual`, the pane and the hook use it).

## Tests
`python test_elkbench.py`: scratch lock, state and config folders and the sample plans in
`tests\` (stand-in reference screens and OS files are written to the scratch folder), no unit
touched. The plan tests need an analoghealth checkout (`ELKBENCH_TEST_ANALOGHEALTH`, or
`tools.analoghealth` in your config) and are skipped without one. They cover MCP over stdio,
two sessions and a busy claim, the token's one use and session binding, a dialog No, emulator
twins sharing the key, release asking for stock and writing the handoff and log, steps rules,
the emulator-flash gate and the Engine needing every claim.
`python test_plancheck.py`: the plan checker's rules and the templates in `templates/`, with no
analoghealth checkout needed.
`python test_ownerclear.py`: `owner-mods = clear-for-run` and the protocol-3 telos steps against
`fake_telos3.py`, a protocol-3 loader as modsgate prints it (backup, clear, restore, the crash
record, the daemon's gate and release). `python test_ownerclear_seam.py`: the same backup, clear and
restore through the patched modsgate onto drive-loader-ar2's own telos.c, in elekloader's
tests/drive_telos_host.c built in WSL (`OWNERCLEAR_SEAM_MODSGATE`, `OWNERCLEAR_SEAM_HOST`, `ELEKLOADER`;
skipped without them).
`audio\`: `python -m unittest test_audiocheck` there.

## Licence

GPL-2.0-or-later. elkbench is free software: you can redistribute it
and/or modify it under the terms of the GNU General Public License as
published by the Free Software Foundation, either version 2 of the License, or
(at your option) any later version. It is distributed in the hope that it will
be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public
License for more details: [LICENSE](LICENSE) holds version 2.

Not affiliated with Elektron. Analog Rytm, Analog Four, Digitone, Digitakt and Overbridge are
trademarks of Elektron.
