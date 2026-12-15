package uk.org.retallack.jarvis.voice.wakeword

import uk.org.retallack.jarvis.voice.stt.NO_CAPTURE_SESSION_ID

/**
 * The rule for handing the microphone to another app.
 *
 * Android gives the microphone to one app at a time. While the wake-word listener holds
 * a capture, any other app that opens the microphone is silenced or refused outright -
 * MicroCrew's dictation saw `NotReadableError`, and JARVIS's own capture stayed open for
 * hours (see `docs/wake-word-stt-investigation.md` §12).
 *
 * The platform tells us when that happens, through
 * `AudioManager.AudioRecordingCallback` and `AudioManager.getActiveRecordingConfigurations`.
 * Two signals come out of that list:
 *
 * 1. **Another app is recording.** Every active recording carries a *client* audio
 *    session id. Ours come from `AudioRecord.getAudioSessionId()`, so any id in the list
 *    that is not ours belongs to somebody else. (`getClientPackageName()` would say so
 *    directly, but it is a system API that is not public - the session id is the only
 *    evidence available, for us *and* for every other app.)
 * 2. **Our capture was silenced.** `AudioRecordingConfiguration.isClientSilenced()` is
 *    true once the platform has moved the microphone to another app, so our stream is
 *    now delivering zeros.
 *
 * Either signal means: stop capturing, release the `AudioRecord`, and stop the wake-word
 * engine until the other app has finished. `WakeWordService` takes the microphone back
 * afterwards.
 *
 * The policy is expressed as pure functions over plain values so it can be unit tested
 * without Android's audio stack.
 */

/**
 * One active recording, reduced to the only two facts the public API lets us read:
 * which client session owns it, and whether that client has been silenced.
 */
internal data class ActiveRecording(
    val clientAudioSessionId: Int,
    val isSilenced: Boolean,
)

/**
 * True when a recording in [recordings] belongs to an app other than ours.
 *
 * [ourSessionIds] must carry **every** capture this app holds - the wake-word listener's
 * and the STT engine's. A capture left out of it looks like another app's, and the
 * listener then stands itself down for nothing while its own STT engine is recording.
 */
internal fun anotherAppIsRecording(
    recordings: List<ActiveRecording>,
    ourSessionIds: Set<Int>,
): Boolean = recordings.any { it.clientAudioSessionId !in ourSessionIds }

/** True when our own wake-word capture has been silenced by the platform. */
internal fun ourCaptureIsSilenced(
    recordings: List<ActiveRecording>,
    ourCaptureSessionId: Int?,
): Boolean = ourCaptureSessionId != null &&
    ourCaptureSessionId != NO_CAPTURE_SESSION_ID &&
    recordings.any { it.clientAudioSessionId == ourCaptureSessionId && it.isSilenced }

/**
 * True when the wake-word listener must let go of the microphone.
 *
 * @param recordings every entry the platform reported as actively recording
 * @param ourSessionIds the captures this app holds: the wake-word listener's and the STT
 *        engine's
 * @param ourCaptureSessionId this listener's own wake-word capture id, or null when it
 *        holds no capture
 */
internal fun shouldYieldMicrophone(
    recordings: List<ActiveRecording>,
    ourSessionIds: Set<Int>,
    ourCaptureSessionId: Int?,
): Boolean = anotherAppIsRecording(recordings, ourSessionIds) ||
    ourCaptureIsSilenced(recordings, ourCaptureSessionId)

/**
 * Why the wake-word listener must not open a capture. Carries its own log [logMessage] so
 * the decision and the line in the log cannot drift apart.
 */
internal enum class ListenerStartRefusal(val logMessage: String) {
    ALREADY_LISTENING("Not starting the listener - it is already listening"),
    MIC_YIELDED("Not starting the listener - another app has the microphone"),
    COMMAND_IN_FLIGHT("Not starting the listener - a voice command holds the microphone"),
    STT_HOLDS_MIC("Not starting the listener - the speech engine holds the microphone"),
}

/**
 * Whether the wake-word listener may open a capture now.
 *
 * Returns null when it may start, otherwise the reason it must not.
 *
 * The listener and the STT engine both open an `AudioRecord` on `VOICE_RECOGNITION`, and
 * two concurrent captures on the same source starve one of them. So the listener may only
 * be armed when nothing else of ours holds the microphone.
 *
 * @param forced true for the one caller that runs at the *end* of a command - the resume
 *        path - which is allowed to re-arm even though it is the command that released
 *        the microphone. It still cannot start a second listener ([ALREADY_LISTENING]) or
 *        take the microphone back off another app ([MIC_YIELDED]).
 */
internal fun listenerStartRefusal(
    listeningJobActive: Boolean,
    micYieldedToOtherApp: Boolean,
    commandInFlight: Boolean,
    sttCaptureSessionId: Int,
    forced: Boolean = false,
): ListenerStartRefusal? = when {
    listeningJobActive -> ListenerStartRefusal.ALREADY_LISTENING
    micYieldedToOtherApp -> ListenerStartRefusal.MIC_YIELDED
    forced -> null
    commandInFlight -> ListenerStartRefusal.COMMAND_IN_FLIGHT
    sttCaptureSessionId != NO_CAPTURE_SESSION_ID -> ListenerStartRefusal.STT_HOLDS_MIC
    else -> null
}
