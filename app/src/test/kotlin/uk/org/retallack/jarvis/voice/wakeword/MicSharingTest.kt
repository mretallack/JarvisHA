package uk.org.retallack.jarvis.voice.wakeword

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import uk.org.retallack.jarvis.voice.stt.NO_CAPTURE_SESSION_ID

/**
 * The microphone-sharing policy: when the wake-word listener must give the microphone
 * to another app ([shouldYieldMicrophone]), and when it may open a capture at all
 * ([listenerStartRefusal]). See `docs/wake-word-stt-investigation.md` §13 and §14.
 */
class MicSharingTest {

    private val wakeWordSession = 3473
    private val sttSession = 3600

    private fun ours(sessionId: Int = wakeWordSession, isSilenced: Boolean = false) =
        ActiveRecording(sessionId, isSilenced)

    private fun theirs(isSilenced: Boolean = false) = ActiveRecording(99, isSilenced)

    /** The captures this app holds while the wake-word listener is recording. */
    private fun weHold() = setOf(wakeWordSession)

    @Test
    fun `quiet microphone keeps the wake word listening`() {
        assertFalse(
            shouldYieldMicrophone(listOf(ours()), weHold(), wakeWordSession),
            "Only our own capture is active, so the wake word keeps the microphone",
        )
    }

    @Test
    fun `our own STT capture is not another app`() {
        // The regression from 2026-12-15: the STT engine's session id was missing from the
        // set of our own captures, so the listener counted its own Whisper capture as a
        // foreign app and stood itself down for nothing.
        assertFalse(
            shouldYieldMicrophone(
                listOf(ours(sttSession), ours(wakeWordSession)),
                setOf(wakeWordSession, sttSession),
                wakeWordSession,
            ),
            "Both recordings are ours, so the wake word keeps the microphone",
        )
    }

    @Test
    fun `our own STT capture alone does not yield`() {
        // The listener holds no capture of its own while the STT engine records.
        assertFalse(
            shouldYieldMicrophone(listOf(ours(sttSession)), setOf(sttSession), null),
        )
    }

    @Test
    fun `nothing recording does not yield`() {
        assertFalse(shouldYieldMicrophone(emptyList(), weHold(), wakeWordSession))
    }

    @Test
    fun `another app recording makes us yield`() {
        assertTrue(
            shouldYieldMicrophone(listOf(ours(), theirs()), weHold(), wakeWordSession),
            "A second session id means another app has the microphone",
        )
    }

    @Test
    fun `our silenced capture makes us yield`() {
        assertTrue(
            shouldYieldMicrophone(listOf(ours(isSilenced = true)), weHold(), wakeWordSession),
            "The platform already moved the microphone away, so stop capturing",
        )
    }

    @Test
    fun `another app alone still makes us yield`() {
        // Their config can be reported without ours when we are not capturing.
        assertTrue(shouldYieldMicrophone(listOf(theirs()), weHold(), wakeWordSession))
    }

    @Test
    fun `we stay off the microphone while we hold no capture`() {
        // While we are yielded the platform may report an anonymous entry; we must keep
        // recognising it, or the microphone would be grabbed back from a dictating app.
        assertTrue(
            shouldYieldMicrophone(
                listOf(ActiveRecording(NO_CAPTURE_SESSION_ID, false)),
                emptySet(),
                null,
            ),
        )
    }

    @Test
    fun `an empty list always reclaims`() {
        assertFalse(shouldYieldMicrophone(emptyList(), emptySet(), null))
    }

    @Test
    fun `another app's silence flag is not our silence`() {
        assertFalse(ourCaptureIsSilenced(listOf(theirs(isSilenced = true)), wakeWordSession))
    }

    @Test
    fun `holding no capture cannot be silenced`() {
        assertFalse(ourCaptureIsSilenced(listOf(ours(isSilenced = true)), null))
        assertFalse(
            ourCaptureIsSilenced(
                listOf(ActiveRecording(NO_CAPTURE_SESSION_ID, true)),
                NO_CAPTURE_SESSION_ID,
            ),
        )
    }

    @Test
    fun `a quiet microphone with nothing in flight lets the listener start`() {
        assertEquals(
            null,
            listenerStartRefusal(
                listeningJobActive = false,
                micYieldedToOtherApp = false,
                commandInFlight = false,
                sttCaptureSessionId = NO_CAPTURE_SESSION_ID,
            ),
        )
    }

    @Test
    fun `a voice command in flight stops the listener starting`() {
        // The regression from 2026-12-15: MainActivity.onStart re-armed the service while
        // Whisper was capturing, planting a second AudioRecord that starved the one the
        // listener was left holding.
        assertEquals(
            ListenerStartRefusal.COMMAND_IN_FLIGHT,
            listenerStartRefusal(
                listeningJobActive = false,
                micYieldedToOtherApp = false,
                commandInFlight = true,
                sttCaptureSessionId = NO_CAPTURE_SESSION_ID,
            ),
        )
    }

    @Test
    fun `the speech engine holding the microphone stops the listener starting`() {
        assertEquals(
            ListenerStartRefusal.STT_HOLDS_MIC,
            listenerStartRefusal(
                listeningJobActive = false,
                micYieldedToOtherApp = false,
                commandInFlight = false,
                sttCaptureSessionId = sttSession,
            ),
        )
    }

    @Test
    fun `the resume at the end of a command may re-arm`() {
        assertEquals(
            null,
            listenerStartRefusal(
                listeningJobActive = false,
                micYieldedToOtherApp = false,
                commandInFlight = true,
                sttCaptureSessionId = sttSession,
                forced = true,
            ),
        )
    }

    @Test
    fun `a forced start still cannot double the listener`() {
        assertEquals(
            ListenerStartRefusal.ALREADY_LISTENING,
            listenerStartRefusal(
                listeningJobActive = true,
                micYieldedToOtherApp = false,
                commandInFlight = false,
                sttCaptureSessionId = NO_CAPTURE_SESSION_ID,
                forced = true,
            ),
        )
    }

    @Test
    fun `a forced start still cannot take the microphone off another app`() {
        assertEquals(
            ListenerStartRefusal.MIC_YIELDED,
            listenerStartRefusal(
                listeningJobActive = false,
                micYieldedToOtherApp = true,
                commandInFlight = false,
                sttCaptureSessionId = NO_CAPTURE_SESSION_ID,
                forced = true,
            ),
        )
    }

    @Test
    fun `every refusal explains itself in the log`() {
        ListenerStartRefusal.entries.forEach {
            assertTrue(it.logMessage.startsWith("Not starting the listener - "), "$it")
        }
    }
}
