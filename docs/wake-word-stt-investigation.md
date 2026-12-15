# Wake Word & STT Reliability — Investigation Log

Running log of the voice pipeline problems on the Moto G52 test device and what has been
tried. **Read this before changing wake-word or STT behaviour.**

Device context that drives most of this: **3.6 GB RAM, 2.6 GB swap, chronically
memory-starved.** The kernel low-memory killer (LMK) fires constantly and reaps
background apps indiscriminately (Firefox, Telegram, Nextcloud, weather apps, etc.).

---

## Symptom summary

1. App silently stops after a while — no crash, no ANR.
2. "Hey Jarvis" recognised, but every command answered "I didn't catch that."
3. Chat list only updated when navigating away and back.
4. First word of a spoken command was clipped.
5. Wake word died and never came back until the app was manually opened.

---

## Findings and fixes (in the order they were found)

### 1. App killed by the OS (LOW_MEMORY)

**Evidence:** `dumpsys activity exit-info` showed **every** JarvisHA exit as
`reason=3 (LOW_MEMORY)`, rss 89–350 MB. Live `lowmemorykiller` lines confirmed.

**Cause:** the app held ~160 MB of Sherpa-ONNX/Whisper native heap while running the
wake-word foreground service, in a process the LMK considered expendable.

**Tried:**
| Change | Result |
|---|---|
| Wake word moved to dedicated `:wakeword` process | ✅ Works — listener survives main app death |
| Removed `android:largeHeap="true"` | ✅ No benefit lost; reduced process ceiling |
| `AppForegroundState` to release model when backgrounded | ✅ Worked, but caused the bug in §5 |

**Side effect:** a headless process has no activities, so `isAppForeground` was always
false there and the model was released the instant it loaded. Fixed by also tracking
active wake-word *sessions*, not just visible activities.

---

### 2. "I didn't catch that" on every command

**Evidence:** log showed recognition completing, then `finalText == null`.

**Cause:** `WakeWordService` subscribed to `sttEngine.results` **after** listening
finished. The result had already been emitted, so the collector raced and always missed it.

**Fix:** subscribe *before* `startListening()`, collect into a `CompletableDeferred`,
await with a timeout. Also added `timestampMs` to `SttResult` to discard stale results
replayed from the engine's `replay = 1` buffer.

**Result:** ✅ Works.

---

### 3. Whisper repetition loops

**Evidence:** `Whisper result: 'turn kitchen radio on turn kitchen radio on ... (x31)'`
→ Home Assistant replied "No matching devices found" (it cannot parse a 200-word string).
A silent clip produced `'[ Inaudible ]'`.

**Cause:** Whisper fails to emit an end-of-text token on poor-quality audio and loops.

**Tried:**
| Change | Result |
|---|---|
| `collapseRepetitions()` — collapse whole-string / immediate repeats | ✅ Works (7 unit tests) |
| Skip transcription when VAD saw no speech | ✅ Works — stopped the `[ Inaudible ]` hallucination |

**Important:** this was a *symptom* fix. The real cause was §4.

---

### 4. Near-silent microphone (root cause of #3)

**Evidence:** on a failed run, `Mic level: peak=133` for a full 15 s — essentially room
noise. Good runs showed `peak=4692` / `peak=6746` / `peak=13037`.

**Cause:** the wake-word service held an `AudioRecord`, then the STT engine opened a
**second** one on the same source. Android starves the second session.

**Fix:** `pauseWakeWordCapture()` releases the wake-word `AudioRecord` before STT
captures, and `resumeWakeWordCapture()` restores it afterwards.

**Result:** ✅ Works. peak went from ~133 → thousands.

---

### 5. First word clipped / prompt beep recorded

**Evidence:**
```
20:39:59  Wake word detected
20:40:02  Beep played - microphone is live
20:40:07  Mic level: peak=13037, speechDetected=true
```
Earlier, the beep landed in the recorded buffer and set `hasDetectedSpeech` immediately,
so VAD timing and the Whisper window started on the tone, not the speech.

**Cause:** the beep played *before* the mic was ready (the code did
`Thread.sleep(250)` + `Thread.sleep(300)` + setup, then recorded), so the prompt was
"speak now" while nothing was listening. The beep audio was then captured.

**Fix (all five):**
1. `discardAudioUntil()` — drop captured audio during the beep window
2. Capture starts **before** the beep, so the mic is genuinely live when you hear it
3. `warmUp()` / model load happens **before** the beep
4. Beep audio no longer influences `hasDetectedSpeech`
5. Model load moved to a dedicated thread (`whisper-model-loader`) so it no longer
   competes with the audio path on `Dispatchers.IO`

**Result:** ✅ Works. `'What time is it?'` recognised in full, first word intact, stop
on silence at 5 s instead of running to the 13 s max.

**Note:** on a cold start there is now a **~2.5 s pause before the beep** (the honest
prompt). This is a deliberate trade — see §7.

---

### 6. Chat list didn't update live

**Evidence:** messages were written by `:wakeword` but the UI (main process) was stale
until the screen was recreated.

**Cause:** Room's `InvalidationTracker` is **per-process**. Cross-process writes don't
notify the other process's observers.

**Fix:** `ConversationSync.notifyChanged()` broadcasts `ACTION_CONVERSATION_CHANGED`
from the writing process; the UI registers a receiver and restarts its Room observation.
Signalled immediately after the user message, and again when the command completes.

**Result:** ✅ Works.

---

### 7. Wake word model retention / memory trade-off ⚠️ IMPORTANT

Two attempts, one of which **failed in production**:

**Attempt A — keep model warm for 10 minutes.**
- Rationale: avoid a ~2.5 s reload on every command.
- Added `wakeWordServiceRunning` signal to `AppForegroundState` + a pre-warm at service start.
- **RESULT: FAILED.** `:wakeword` grew to **387 MB** and was **killed** at 15:12
  (`reason=3 LOW_MEMORY, rss=159MB`). Wake word was then dead for ~4 hours because
  nothing restarted it.
- **REVERTED.**

**Attempt B — current state: 30 s idle timeout, no pre-warm.**
- `idleTimeoutMs = 30 * 1000L`
- Model releases ~30 s after each command. Measured: native heap 234 MB → 34 MB,
  PSS 148 MB.
- **RESULT: ✅ Stable.** Process stays small (the ~100–134 MB range that survived a
  full day previously).

**Current behaviour:**
```
command → model resident (~240 MB native) → released 30 s later (~34 MB)
```

**Subtlety:** `scheduleIdleRelease()` is called while the session is still marked active,
so it takes the *timer* branch rather than releasing immediately. This is why release is
30 s, not instant — and it means a follow-up command within 30 s is warm. Intentional,
but note it if you change the session lifecycle.

---

### 8. Wake word dead after being killed / after reboot

**Evidence:** after the 15:12 kill, wake word never returned until the app was opened.
`JarvisApplication.autoStartWakeWordService()` claimed to handle "phone reboot", but there
was **no boot receiver**.

**Fixes:**
- `START_STICKY` + null-intent handling, so the system restarts the service after an LMK
  kill. Verified on device: `stopIfKilled=false`.
- `onTaskRemoved()` — swipe-away keeps the listener running.
- `BootReceiver` + `RECEIVE_BOOT_COMPLETED` for `BOOT_COMPLETED`, `MY_PACKAGE_REPLACED`,
  `QUICKBOOT_POWERON`. Verified registered in `dumpsys package`. **Note: see §10 — on
  Android 14+ this receiver cannot start the microphone service, so it now posts a
  "tap to resume" notification instead.**

**Result:** ✅ Verified on device.

---

### 9. Wake word sensitivity setting was inert

Three separate bugs:

1. **Never persisted.** The setup wizard's slider only updated in-memory UI state;
   `completeSetup()` saved only the HA url/token. The DataStore key existed but nothing
   read or wrote it.
2. **Never applied.** `WakeWordService` never called `wakeWordEngine.setSensitivity()`, so
   the engine kept its built-in default of `0.5`.
3. **The log lied about the threshold.** `isDetected()` used
   `0.95f - (sensitivity * 0.45f)` but the log printed `0.9f - (sensitivity * 0.8f)`.
   At the default that meant logging **0.50** while actually applying **0.725**.

**Fixes:** persist from setup; load and apply in the service; single-source
`LiteRtWakeWordEngine.detectionThreshold()` used by both decision and log (5 unit tests);
sensitivity control added to Settings.

**Result:** ✅ Verified: `Sensitivity set to 0.5 (detection threshold 0.725)`.

**⚠️ Direction is counter-intuitive:** LOWER sensitivity = HIGHER threshold = FEWER false
positives. Slider **left** = fewer false triggers; **right** = more responsive.

| Sensitivity | Threshold | False triggers |
|---|---|---|
| 0% | 0.95 | fewest |
| 50% (default) | 0.725 | — |
| 100% | 0.50 | most |

---

### 10. Wake word deaf after Android 17 upgrade (microphone FGS from BOOT_COMPLETED) ⚠️

**Evidence:** after the phone was upgraded to Android 17, the wake-word listener started
at boot but captured nothing. Logcat showed the service starting and then being denied the
microphone:

```
I ActivityManager: Background started FGS: Allowed [... code:SYSTEM_ALLOW_LISTED ...]
I ActivityManager: Start proc ...:wakeword for started-service ...WakeWordService
W ActivityManager: Foreground service started from background can not have
    location/camera/microphone access: service ...WakeWordService
```

`dumpsys activity services` was empty and `ProcStatsManager` reported *"No process
…:wakeword for service WakeWordService"* — the listener never came back.

**Cause:** a platform restriction, not a bug in the app.

- Android 11+: a microphone/camera/location foreground service started **while the app is
  in the background** is denied that resource. The service runs but is deaf.
- Android 14+ (targetSdk ≥ 34): the system **forbids launching a `microphone` foreground
  service from a `BOOT_COMPLETED` receiver** outright.

The app targets SDK 34, so the `BootReceiver` → `WakeWordService` path could never have
the microphone on modern Android. (The earlier "✅ Verified" note in §8 only verified the
receiver was *registered*, not that it could actually hear.)

**Fix — start the listener only from a foreground context:**

| Where | Behaviour |
|---|---|
| `BootReceiver` | No longer starts the service. Posts a **"tap to resume"** notification (`WakeWordNotifications`). |
| `MainActivity.onStart()` | Arms the listener from a visible activity — the only context where the mic is granted. Also clears the prompt. |
| `JarvisApplication` | No longer auto-starts the service (it ran before any activity was visible, so it could only produce a deaf listener). |
| `WakeWordService` | Detects microphone denial (`AudioRecord` throws / `recordingState != RECORDING`) and, instead of dying silently, posts the resume prompt and stops. |

**Accepted trade-off:** after a reboot (or app update) the user must tap the notification
once to re-arm the listener. This is the platform-mandated behaviour for a wake-word
service on Android 14+; there is no way to arm the microphone from the background. A
foreground start (app launch, widget tap, notification tap) is required.

**Do not** try to "fix" this by starting the microphone service from `BOOT_COMPLETED` or
from `Application.onCreate()` — it will start but be deaf, which is worse than an honest
prompt.

### 11. Swapped the wake-word engine: OpenWakeWord → microWakeWord

**Motivation:** outstanding issue #1 — the OpenWakeWord (OWW) `hey_jarvis` v0.1 models are
from 2023 and produced confident false positives (0.97/0.98) the sensitivity slider could
not suppress. microWakeWord's models are actively maintained by ESPHome / Home Assistant
Voice, ship a VAD model, and are ~50 KB INT8 instead of ~2.7 MB of float models. See
`docs/microwakeword-migration-plan.md` for the full plan.

**What changed:**

| | Before | After |
|---|---|---|
| Engine | `LiteRtWakeWordEngine` (Kotlin + `org.tensorflow:tensorflow-lite`) | `MicroWakeWordEngine` (JNI → `:microwakeword` NDK module) |
| Preprocessing | 2 TFLite models (melspectrogram, embedding) | TFLite-Micro **audio frontend** (C, `kissfft`), 40 features / 10 ms step |
| Assets | `assets/models/{melspectrogram,embedding_model,hey_jarvis}.tflite` | `assets/wakeword/hey_jarvis.tflite` (v2) + `hey_jarvis.json` |
| Audio chunk | `FRAME_SIZE` 1152 (72 ms) | `FRAME_SIZE` **160 (10 ms)** |
| Cutoff | `detectionThreshold(s)=0.95-(s*0.45)` | `detectionCutoff(s, manifestCutoff)` |

The classifier and the audio frontend run in a **native library** (`libmicrowakeword.so`)
built from a new Gradle module `:microwakeword`, closely ported from Home Assistant's
Android app (Apache-2.0, module `microwakeword/`) with `tflite-micro` + `kissfft` pulled
in via CMake `FetchContent` (pinned URL + SHA256). This is the project's **first native
code**. Only `arm64-v8a` is built; the library is 16 KB-page aligned for Android 15+.

**Sensitivity mapping** (single-sourced in `MicroWakeWordEngine.detectionCutoff`):

```
detectionCutoff(s, manifestCutoff) = (manifestCutoff + (0.5 - s) * 0.2).coerceIn(0.5, 0.99)
```

Semantics are preserved: **lower sensitivity = higher cutoff = fewer false positives**.
Default (0.5) uses the model's validated `probability_cutoff` (0.97 for hey_jarvis v2);
the slider nudges ±0.1 around it.

**Warm-up:** the microWakeWord frontend needs 1–2 s of background audio to prime its noise
estimate — without it a wake word immediately after start is missed. `startListening()`
feeds ~4 s (400 × 160 samples) of synthetic low-level Gaussian noise (stddev 25, seed 42),
matching Home Assistant's approach.

**Manifest:** the model ships a JSON manifest (`probability_cutoff`, `feature_step_size`,
`sliding_window_size`) parsed by `MicroWakeWordModelConfig` (kotlinx.serialization). For
hey_jarvis v2: `0.97 / 10 / 5`. The cutoff is a **constructor argument** of the native
engine, so changing sensitivity recreates it on the next `startListening()`.

**Verification (on the Moto G52):** native lib loads; engine initialises
`stride=3, inputScale=0.101961, inputZeroPoint=-128, arena=65536 bytes`; 4 instrumented
tests pass (assets load, 30 s of silence does **not** trigger detection, reset/close are
safe); `long` idle produces no false detections. Positive detection (a real "Hey Jarvis")
is confirmed by voice only.

**New log markers:** `Loaded model 'Hey Jarvis' v2 (cutoff=…, step=…, window=…)`,
`Engine initialized: stride=…, inputScale=…`, `microWakeWord listening (cutoff=…, window=…)`.

---

## 12. The wake word held the microphone for hours (§4 revisited)

**Symptom:** with JARVIS running, every other app that asked for the microphone failed.
MicroCrew's dictation showed *"Microphone is unavailable - another app may be using it"*
(`NotReadableError`).

**Evidence:** `dumpsys audio` showed `rec update … src:VOICE_RECOGNITION pack:uk.org.retallack.jarvis`
with **no matching `rec stop`** for hours at a time — 6h42m, then 2h18m. `appops get … RECORD_AUDIO`
read `allow; time=+2h18m ago (running)`.

**Cause:** two separate faults.

1. **By design, the listener held a `VOICE_RECOGNITION` capture continuously.** Android
   allocates the microphone to one app at a time, so an always-on capture blocks every
   other app. This is a platform rule (§4 was the same rule, seen from the other side).
2. **The capture leaked on error paths.** `WakeWordService.captureAudio()` only released the
   `AudioRecord` when the *caller* called `releaseAudioRecord()`. A read error (`break`), or
   any exception out of `processAudio()`, returned from the function with the record still
   recording and the field still pointing at it.

**Fixes:**

| Change | Where |
|---|---|
| The read loop is wrapped in `try/finally`; the record is always stopped and released | `WakeWordService.captureAudio()` |
| `releaseAudioRecord()` stops and releases in separate `try` blocks (a failing `stop()` no longer skips `release()`) | `WakeWordService` |
| The microphone is **handed to any other app that asks**, and taken back afterwards | `WakeWordService` + `MicSharing.kt` |
| An `AudioRecord` that fails to open is released, and leaves the engine *retryable* (`READY`, not a permanent `ERROR`) | `SherpaOnnxSttEngine.recordAudio()` |

**How the yield is detected** — the platform tells us, we do not poll for it. A single
`AudioManager.AudioRecordingCallback` is registered while the service runs; Android calls it
the moment any app opens or closes a recording. Two signals mean "let go":

- **Another app is recording.** Each active recording carries a *client* audio session id;
  ours is `AudioRecord.getAudioSessionId()`, so any other id in the list is somebody else.
  (`getClientPackageName()` would say so directly but is a **system API**, not in the public
  SDK — and the `Executor` overload of `registerAudioRecordingCallback` is not public either.)
- **Our capture was silenced.** `AudioRecordingConfiguration.isClientSilenced()` (API 29+)
  turns true once the platform has already given the microphone away, so our stream is zeros.

Either one stops the listener, releases the capture and stops the engine. A 2 s poll then
re-arms the wake word once no recording that is not ours remains — a poll rather than a
"they stopped" callback, because on some Android versions another app's recording is not
reported to us at all, so we could never learn the microphone was free.

**New log markers:** `Watching for other apps' recordings (microphone sharing enabled)`,
`Another app is recording (sessions=…, ours=…) - releasing the microphone`,
`Wake word paused - microphone handed to the other app`,
`Microphone free again - re-arming the wake word`,
`Audio capture stopped - microphone released`.

**Accepted behaviour:** while JARVIS is idle *and nothing else is recording*, it still holds
the microphone — that is what an always-on wake word is. It now lets go the moment another
app asks, which is what MicroCrew needs.

---

## 13. Two faults in the 18:57 logs (2026-12-15)

**Symptom:** one spoken command came back as *"turn living room light off"* **50 times**, and
Home Assistant answered "No matching devices found". The next attempt worked.

**Fault 1 — the repetition guard needed a whole number of repeats.**

`Whisper result: 'turn living room light off …'` was **251 words**: the phrase 50 times plus a
trailing "turn". `collapseWordLoop()` required `n % period == 0`, so a partial last cycle
defeated it, no `Collapsing Whisper repetition loop` line was logged, and the 251-word string
went to Home Assistant unchanged. The fallback only strips *adjacent* duplicate words, which
does nothing to a repeated phrase.

| Change | Where |
|---|---|
| The last cycle may be partial; three cycles' worth of words must still fit | `SherpaOnnxSttEngine.collapseWordLoop()` |

**Fault 2 — the microphone yield counted JARVIS's own capture as another app's.**

The log said `Another app is recording (sessions=[7385], ours=null)`, but `dumpsys audio`
showed session 7385 was JARVIS's own STT capture:

```
rec update riid:4247 uid:10342 session:7385 src:VOICE_RECOGNITION not silenced pack:uk.org.retallack.jarvis
```

The service knew only the *wake-word* capture's session id, and it holds no capture while the
STT engine records, so every own capture looked foreign. The listener stood itself down for
nothing and logged "staying off it" every 2 s (18:57:38 and 18:58:51).

| Change | Where |
|---|---|
| The STT engine publishes the session id of the capture it holds | `SttEngine.captureSessionId`, `SherpaOnnxSttEngine` |
| The yield policy takes the *set* of our captures, not one id | `MicSharing.kt` — `shouldYieldMicrophone` |

**Not a cause:** the `ASSIST` entry added to the manifest the same evening. The log has no
assist intent, and the microphone work came from the wake word.

**Also seen:** the UI process was killed by the LMK at 18:58:18 (353 MB RSS, swap low) while
the `:wakeword` process survived — the process split doing its job.

---

## 14. The listener that never came back (2026-12-15, 19:19)

**Symptom.** Three commands answered normally (19:15:53, 19:18:26, 19:19:02), and then the
wake word stopped responding for seven minutes while the user was trying it - the
"doesn't respond most of the time" complaint.

| Time | Event |
|---|---|
| 19:18:35.191 | `Resuming wake word capture` (end of a command) |
| 19:18:35.441 | `Audio capture started` - a **fresh** capture 250 ms later (healthy cycle) |
| 19:19:02.958 | `Wake word detected` |
| 19:19:03.024 | `Microphone released` - handed to the STT engine |
| 19:19:03.067 | Whisper's capture opens (session 7817) |
| 19:19:04.458 | `wm_on_create_called ... MainActivity` - the app was opened **inside** the STT window |
| 19:19:05.532 | `Applied wake word sensitivity` - `MainActivity.onStart` called `WakeWordService.start()`, so `startListening()` ran |
| 19:19:05.635 | `Audio capture started` - a **second** `AudioRecord` (session 7833), 2.2 s *before* Whisper's capture ends |
| 19:19:07.881 | Whisper's capture stops (7817); session 7833 is now alone on the microphone |
| 19:19:08.752 | `Resuming wake word capture` - and then **nothing**. `listeningJob?.isActive == true`, so the early return left the starved capture in place instead of opening a new one |
| 19:19:38 → 19:26 | zero detections while the user tried; `dumpsys audio` still listed session 7833 as the app's open recording |

**Cause.** `MainActivity.onStart` re-arms the service on every launch (that is how the
listener comes back after an install), and it did so here *while the STT engine held the
microphone*. That planted a second capture - the condition this document already names as
starving the audio - and then the resume path could not repair it, because it refuses when
a job is already active. The listener kept a capture it never re-made and stayed deaf until
the service was restarted.

**Corroboration.** The only transcript Whisper got wrong all evening was in the overlapped
window (`'What times it?'` - "is" dropped); the two clean cycles read `'What time is it?'`
exactly.

**Why it feels like "most of the time".** Only one collision is needed and the damage is
permanent - the listener holds that capture until the service restarts. Nothing in a normal
session repairs it.

**Fix.** The start decision is now a pure function, `listenerStartRefusal()` in
`MicSharing.kt`, so the decision and its log line cannot drift:

| Guard | Refusal |
|---|---|
| a listener job is active | `ALREADY_LISTENING` |
| the microphone was yielded to another app | `MIC_YIELDED` |
| `commandInFlight` is set | `COMMAND_IN_FLIGHT` - the regression above |
| `sttEngine.captureSessionId != NO_CAPTURE_SESSION_ID` | `STT_HOLDS_MIC` |

`commandInFlight` is set in `onWakeWordDetected()` before anything else and cleared in the
`finally` that *always* runs, so neither a throw out of `pauseWakeWordCapture()` nor a
cancellation can strand the listener. `startListening(force = true)` exists for exactly one
caller - `resumeWakeWordCapture()` at the end of a command - which must re-arm; it still
cannot start a second listener or take the microphone off another app.

**Verified.** 217 unit tests green (7 new in `MicSharingTest`); live
`Not starting the listener - it is already listening` when the app is opened with the
listener already armed; two commands after the install ended with `Resuming wake word
capture` followed by a fresh `Audio capture started`, with no second capture.

---

## Known outstanding issues

1. ~~**False positives.**~~ **Addressed by the microWakeWord swap (§11).** The OWW v0.1
   models scored 0.97/0.98 against a 0.5–0.79 threshold — genuinely confident detections
   the slider could not suppress. The actively-maintained microWakeWord v2 model replaces
   them; the cutoff is now derived from the model's own manifest.
2. **App never comes to the foreground on wake.** `ACTION_WAKE_WORD` is declared and
   handled in `MainActivity` but **nothing ever sends it**.
3. **Diagnostic logging still present.** `Mic level: peak=...` every ~5 s in
   `SherpaOnnxSttEngine`, plus phase markers. Useful for debugging; should be gated
   behind a debug flag or removed before release.
4. **Cold-start delay.** ~2.5 s between detection and the beep when the model isn't warm.
   Could be reduced by a *bounded* keep-warm (e.g. 2 min) if memory allows — but see §7,
   this already went wrong once. Do not raise it without measuring the process size.
5. **Device memory pressure is the underlying constraint.** JarvisHA can be made small,
   but the LMK on this device reaps apps aggressively regardless.

---

## Debugging technique that worked

Pull the app's own logs with a large-enough buffer:

```bash
adb logcat -b all -G 4M          # default 256 KiB gets overwritten constantly
adb logcat -b all -c             # clear before a test
# ...reproduce...
adb logcat -d -v threadtime | grep -E "SherpaSTT|WakeWordService|MicroWakeWord"
```

Forensics when logs have rotated:
```bash
adb shell dumpsys activity exit-info uk.org.retallack.jarvis   # kill reasons
adb shell dumpsys meminfo uk.org.retallack.jarvis:wakeword     # process size
adb shell dumpsys activity services uk.org.retallack.jarvis    # stopIfKilled, FGS state
adb shell dumpsys package  uk.org.retallack.jarvis | grep -A3 BootReceiver
```

**Key log markers to look for:**

| Marker | Meaning |
|---|---|
| `STT warm before prompt: true (took Nms)` | model loaded; >2000ms means cold |
| `Capture started; prompting user now` | mic is live |
| `Beep played - microphone is live` | prompt is honest |
| `Capture window open (beep discarded)` | beep excluded from recording |
| `Mic level: peak=...` | healthy is thousands; <200 means dead/contended mic |
| `Silence detected after speech` | clean endpoint (good) |
| `Max recording time reached` | VAD never found the end (suspect beep bleed) |
| `Idle timeout reached, releasing` | model released, next command is cold |
| `Restarted by system after being killed` | sticky restart worked |
| `Collapsing Whisper repetition loop` | repetition guard fired |
| `Microphone unavailable - posting resume prompt and stopping` | mic denied (background-started FGS); user must tap the prompt |
| `Audio capture started (16kHz, mono, 16-bit)` | microphone genuinely live |
| `Loaded model 'Hey Jarvis' v2 (cutoff=…, step=…, window=…)` | microWakeWord manifest parsed |
| `Engine initialized: stride=…, inputScale=…, arena=… bytes` | native engine created |
| `microWakeWord listening (cutoff=…, window=…)` | detection armed at this cutoff |
| `Wake word detected` | wake word fired |
| `Not starting the listener - a voice command holds the microphone` | the regression above: something tried to arm a second capture during STT |
| `Not starting the listener - the speech engine holds the microphone` | same, caught by the STT session id instead of the flag |
| `Not starting the listener - it is already listening` | harmless: the app was opened while the listener was armed |

---

## Guidance for future changes

- **Do not increase model retention without measuring `:wakeword` RSS.** It got killed at
  387 MB. Verified stable at ~148 MB PSS / 34 MB native heap idle.
- **Keep the model load off the audio path.** It must not block the `AudioRecord` opening.
- **Never subscribe to `sttEngine.results` after capture starts** — the result races.
- **Always clear the log buffer before a reproduction** (`adb logcat -b all -c`), and use
  `-b all -G 4M`. The default buffer is far too small.
- **Reinstalling the APK kills both processes** and does not restart the listener until
  the app is launched. Expect "wake word dead" right after an install.
- **Never start the microphone foreground service from a background context**
  (`BOOT_COMPLETED`, `Application.onCreate()`, a bare sticky restart). Android will let
  the service start but deny it the microphone, producing a deaf listener. Arm it only
  from a foreground context (visible activity, widget, or notification tap). See §10.
- **Never open a second capture while one is in flight.** The listener and the STT engine
  both record `VOICE_RECOGNITION`, and two concurrent sessions starve one of them (§14).
  `MainActivity.onStart` calling `WakeWordService.start()` is safe *only* because
  `startListening()` consults `listenerStartRefusal()` first. Bypassing that guard (§14's
  `commandInFlight` / `sttEngine.captureSessionId` checks) re-creates a listener that stays
  deaf until the service is restarted - and it looks exactly like "the wake word stopped
  working".
