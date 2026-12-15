package uk.org.retallack.jarvis.voice.stt

import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.StateFlow

/**
 * State of the STT engine.
 */
enum class SttState {
    /** Not initialized or released. */
    UNINITIALIZED,

    /** Initialized and ready to accept audio. */
    READY,

    /** Actively listening and processing audio. */
    LISTENING,

    /** Processing final result (VAD detected end of speech). */
    PROCESSING,

    /** Error state - must be re-initialized. */
    ERROR,
}

/**
 * Result from STT recognition.
 */
data class SttResult(
    val text: String,
    val isFinal: Boolean,
    val confidence: Float = 1.0f,
    /**
     * Wall-clock time this result was produced. Used by consumers to discard stale
     * results replayed from the engine's `replay = 1` buffer at the start of a new
     * listening session. Defaults to 0 (unknown) so existing call sites are unaffected.
     */
    val timestampMs: Long = 0L,
)

/**
 * The session id that means "this app holds no capture".
 *
 * Android reports every active recording by its *client* audio session id and hides the
 * owning package, so a listener that shares the microphone can only recognise this app's
 * own captures by id. See `shouldYieldMicrophone` in the wake-word listener.
 */
const val NO_CAPTURE_SESSION_ID = 0

/**
 * Interface for speech-to-text engines.
 * Implementations include Sherpa-ONNX (offline) and potentially others.
 */
interface SttEngine {

    /** Current state of the engine. */
    val state: StateFlow<SttState>

    /** Flow of recognition results (partial and final). */
    val results: Flow<SttResult>

    /**
     * Session id of the capture this engine is holding, or [NO_CAPTURE_SESSION_ID] when it
     * holds none.
     *
     * The wake-word listener reads this to tell an STT capture of ours apart from another
     * app's recording. Both run in the same process, so a plain property is enough.
     */
    val captureSessionId: Int get() = NO_CAPTURE_SESSION_ID

    /**
     * Initialize the engine with model files.
     * @param modelPath path to the model directory
     * @return true if initialization succeeded
     */
    suspend fun initialize(modelPath: String): Boolean

    /**
     * Start listening for speech.
     * Audio should be fed via [processAudio].
     */
    suspend fun startListening()

    /**
     * Feed audio data to the recognizer.
     * @param samples PCM 16-bit audio samples (mono, 16kHz)
     */
    suspend fun processAudio(samples: ShortArray)

    /**
     * Stop listening and finalize recognition.
     */
    suspend fun stopListening()

    /**
     * Release all resources held by the engine.
     */
    suspend fun release()

    /**
     * Check if the required model is available.
     */
    fun isModelAvailable(modelPath: String): Boolean

    /**
     * Ensure the model is loaded and ready ahead of time.
     *
     * Lets callers warm the engine *before* prompting the user to speak, so no model load
     * sits in the critical path between the prompt and the start of capture.
     *
     * @return true if the engine is ready
     */
    suspend fun warmUp(): Boolean = true

    /**
     * Discard captured audio until the given wall-clock time.
     *
     * Used to exclude a prompt/confirmation tone from the recording when the microphone
     * opens at the same moment the tone plays.
     */
    fun discardAudioUntil(untilMs: Long) {}
}
