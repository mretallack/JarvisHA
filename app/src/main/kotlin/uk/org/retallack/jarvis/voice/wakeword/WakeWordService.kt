package uk.org.retallack.jarvis.voice.wakeword

import android.app.Application
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioRecordingConfiguration
import android.media.MediaRecorder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import uk.org.retallack.jarvis.data.db.ConversationSync
import uk.org.retallack.jarvis.voice.AppForegroundState
import uk.org.retallack.jarvis.voice.stt.NO_CAPTURE_SESSION_ID
import javax.inject.Inject

/**
 * Foreground service that continuously listens for the "Hey Jarvis" wake word.
 *
 * Based on Dicio's approach:
 * - Foreground Service with START_STICKY for persistence
 * - AudioRecord with VOICE_RECOGNITION source at 16kHz mono
 * - Continuous loop reading audio frames and passing to wake word engine
 * - 4-second backoff between detections (prevent echo triggers)
 * - On detection: launch MainActivity with FLAG_ACTIVITY_NEW_TASK
 * - On Android 10+: use full-screen notification if can't start activity from background
 * - Low-priority notification channel
 * - Stop action in notification
 */
@AndroidEntryPoint
class WakeWordService : Service() {

    @Inject
    lateinit var wakeWordEngine: WakeWordEngine

    @Inject
    lateinit var sttEngine: uk.org.retallack.jarvis.voice.stt.SttEngine

    @Inject
    lateinit var ttsEngine: uk.org.retallack.jarvis.voice.tts.TtsEngine

    @Inject
    lateinit var conversationRepository: uk.org.retallack.jarvis.data.repository.ConversationRepository

    @Inject
    lateinit var connectionRepository: uk.org.retallack.jarvis.data.repository.ConnectionRepository

    @Inject
    lateinit var haClient: uk.org.retallack.jarvis.data.ha.HaClient

    @Inject
    lateinit var modelManager: uk.org.retallack.jarvis.voice.ModelManager

    @Inject
    lateinit var wakeWordPreferences: WakeWordPreferences

    @Inject
    lateinit var messageDao: uk.org.retallack.jarvis.data.db.dao.ConversationMessageDao

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var listeningJob: Job? = null
    private var audioRecord: AudioRecord? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var audioManager: AudioManager? = null

    /**
     * True while the microphone has been handed to another app.
     *
     * While set, the wake-word listener must not open a capture: another app is using
     * the microphone and holding a second `AudioRecord` would silence (or block) it.
     * Cleared by [scheduleMicReclaim] once the other app has finished.
     */
    @Volatile
    private var micYieldedToOtherApp = false

    /** Pending "take the microphone back" timer armed while yielded. */
    private var micReclaimJob: Job? = null

    /**
     * True from the moment the wake word fires until its command has been answered and
     * the listener re-armed.
     *
     * While it is set the STT engine owns the microphone, so [startListening] must refuse
     * to open a second capture. Without this guard, anything that re-arms the listener
     * during the STT window - most often `MainActivity.onStart` calling
     * `WakeWordService.start()` because the command itself opened the app - created a
     * *second* `AudioRecord` about two seconds before the STT one closed. Two concurrent
     * captures on the same source starve one of them, and because `listeningJob` was then
     * already active the resume path returned early, leaving the starved capture in place:
     * the listener stayed deaf until the service was restarted. See
     * `docs/wake-word-stt-investigation.md` §14.
     */
    @Volatile
    private var commandInFlight = false

    /**
     * Called by the platform whenever any app's recording starts or stops. This is the
     * yield trigger - Android tells us, rather than us having to poll.
     */
    private val recordingConfigCallback = object : AudioManager.AudioRecordingCallback() {
        override fun onRecordingConfigChanged(configs: MutableList<AudioRecordingConfiguration>) {
            onActiveRecordingsChanged(configs)
        }
    }

    @Volatile
    private var lastDetectionTime: Long = 0L

    /** True when the user explicitly stopped the service; suppresses sticky restart. */
    @Volatile
    private var userStopped = false

    /** Number of times the service has been (re)started, for diagnostics. */
    @Volatile
    private var restartCount = 0

    companion object {
        private const val TAG = "WakeWordService"

        const val NOTIFICATION_CHANNEL_ID = "wake_word_channel"
        const val NOTIFICATION_ID = 1001
        const val ACTION_STOP = "uk.org.retallack.jarvis.STOP_WAKE_WORD"
        const val ACTION_WAKE_WORD = "uk.org.retallack.jarvis.ACTION_WAKE_WORD"

        private const val SAMPLE_RATE = 16000
        private const val CHANNEL_CONFIG = AudioFormat.CHANNEL_IN_MONO
        private const val AUDIO_FORMAT = AudioFormat.ENCODING_PCM_16BIT
        private const val FRAME_SIZE = 160 // 10ms at 16kHz (microWakeWord streaming step)
        private const val DETECTION_BACKOFF_MS = 15000L

        /**
         * How long to stay off the microphone after another app stops recording, before
         * re-arming. Gives a short dictation a clean run instead of fighting for the mic.
         */
        private const val MIC_RECLAIM_DELAY_MS = 2000L

        /** Length of the "speak now" prompt tone. */
        private const val BEEP_DURATION_MS = 300L

        /** Extra margin after the tone before captured audio is kept. */
        private const val BEEP_MARGIN_MS = 150L

        @Volatile
        private var running = false

        /**
         * Start the wake word service.
         * Checks RECORD_AUDIO permission before starting.
         */
        fun start(context: Context) {
            if (ContextCompat.checkSelfPermission(
                    context,
                    android.Manifest.permission.RECORD_AUDIO,
                ) != PackageManager.PERMISSION_GRANTED
            ) {
                Log.w(TAG, "RECORD_AUDIO permission not granted, cannot start")
                return
            }
            val intent = Intent(context, WakeWordService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        /**
         * Stop the wake word service.
         */
        fun stop(context: Context) {
            val intent = Intent(context, WakeWordService::class.java)
            context.stopService(intent)
        }

        /**
         * Check if the service is currently running.
         */
        fun isRunning(): Boolean = running
    }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        running = true
        Log.i(TAG, "WakeWordService created (process=${currentProcessName()})")
    }

    private fun currentProcessName(): String =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            Application.getProcessName()
        } else {
            packageName
        }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Distinguish a user-initiated stop from an automatic restart.
        userStopped = intent?.action == ACTION_STOP

        if (userStopped) {
            Log.i(TAG, "Stop action received")
            stopSelf()
            return START_NOT_STICKY
        }

        if (intent == null) {
            // Redelivered by the system after we were killed (START_STICKY). This is the
            // path that brings wake word back if the low-memory killer reaps us.
            restartCount++
            Log.i(TAG, "Restarted by system after being killed (null intent), restart #$restartCount")
        }

        val notification = createNotification()
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
        } catch (t: Throwable) {
            Log.e(TAG, "Failed to start foreground service due to background restriction", t)
            // The service started but the microphone was refused (Android 14+ refuses a
            // microphone FGS created in the background). Prompt the user to bring the app
            // forward, which re-arms the listener with the microphone granted.
            WakeWordNotifications.postResumeNotification(this)
            running = false
            stopSelf()
            return START_NOT_STICKY
        }

        startWatchingForOtherRecordings()
        startListening()
        // START_STICKY so the system restarts us (with a null intent) if this process is
        // killed for memory. Without it, a single low-memory kill left wake word silently
        // dead until the app was next opened.
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        Log.i(TAG, "WakeWordService destroyed (userStopped=$userStopped, restarts=$restartCount)")
        running = false
        stopWatchingForOtherRecordings()
        stopListening()
        releaseWakeLock()
        serviceScope.cancel()
        super.onDestroy()
    }

    /**
     * Called when the user swipes the app away from recents.
     *
     * The listener is intentionally kept running (that is the point of a wake word), but
     * we must not be left holding the microphone in a bad state. Returning the same
     * sticky semantics keeps the foreground service alive.
     */
    override fun onTaskRemoved(rootIntent: Intent?) {
        super.onTaskRemoved(rootIntent)
        Log.i(TAG, "Task removed; keeping wake word listener running")
    }

    /**
     * Arm the wake-word listener.
     *
     * @param force true only for the resume path at the end of a command, which is
     *        re-arming the listener it released. Everything else - notably the
     *        `WakeWordService.start()` that `MainActivity.onStart` issues - must stand
     *        down while a command holds the microphone, or it plants a second capture.
     */
    private fun startListening(force: Boolean = false) {
        val refusal = listenerStartRefusal(
            listeningJobActive = listeningJob?.isActive == true,
            micYieldedToOtherApp = micYieldedToOtherApp,
            commandInFlight = commandInFlight,
            sttCaptureSessionId = sttEngine.captureSessionId,
            forced = force,
        )
        if (refusal != null) {
            // "already listening" is the normal case, not a noteworthy event.
            if (refusal == ListenerStartRefusal.ALREADY_LISTENING) {
                Log.d(TAG, refusal.logMessage)
            } else {
                Log.i(TAG, refusal.logMessage)
            }
            return
        }

        listeningJob = serviceScope.launch {
            // Initialize TTS for speaking responses
            ttsEngine.initialize("")

            val initialized = wakeWordEngine.initialize()
            if (!initialized) {
                Log.e(TAG, "Failed to initialize wake word engine")
                stopSelf()
                return@launch
            }

            // Apply the user's stored sensitivity, otherwise the engine silently uses its
            // built-in default and the setting has no effect.
            try {
                val sensitivity = wakeWordPreferences.getSensitivity()
                wakeWordEngine.setSensitivity(sensitivity)
                Log.i(TAG, "Applied wake word sensitivity: $sensitivity")
            } catch (e: Exception) {
                Log.w(TAG, "Could not load wake word sensitivity, using default", e)
            }

            wakeWordEngine.startListening()
            captureAudio()
        }
    }

    private fun stopListening() {
        listeningJob?.cancel()
        listeningJob = null
        releaseAudioRecord()
        serviceScope.launch {
            wakeWordEngine.stopListening()
            wakeWordEngine.release()
        }
    }

    private fun releaseAudioRecord() {
        audioRecord?.let {
            try {
                it.stop()
            } catch (e: Exception) {
                Log.w(TAG, "Error stopping audio record", e)
            }
            try {
                it.release()
                Log.i(TAG, "Microphone released")
            } catch (e: Exception) {
                Log.w(TAG, "Error releasing audio record", e)
            }
        }
        audioRecord = null
    }

    /**
     * The microphone could not be acquired.
     *
     * This happens when this microphone-type foreground service was started while the app
     * was in the background - most commonly the system restarting us (START_STICKY) after
     * an LMK kill, or a boot/update. Android denies microphone access in that case:
     *
     * ```
     * W ActivityManager: Foreground service started from background can not have
     *   location/camera/microphone access: service ...WakeWordService
     * ```
     *
     * Rather than sit there silently deaf, stop and post a notification asking the user
     * to tap it, which opens the app and re-arms the listener from the foreground where
     * the microphone is actually granted.
     */
    private fun onMicrophoneUnavailable() {
        Log.w(TAG, "Microphone unavailable - posting resume prompt and stopping")
        WakeWordNotifications.postResumeNotification(this)
        running = false
        stopSelf()
    }

    /**
     * Start watching every app's recording so we can hand the microphone over.
     *
     * Android allocates the microphone to one app at a time, so an always-on
     * `AudioRecord` here blocks every other app (MicroCrew's dictation saw
     * `NotReadableError`). Rather than polling, we ask the platform to tell us:
     * [AudioManager.AudioRecordingCallback] fires the moment any app opens or closes a
     * recording, and reports whether our own capture has been silenced.
     */
    private fun startWatchingForOtherRecordings() {
        if (audioManager != null) return
        val manager = getSystemService(Context.AUDIO_SERVICE) as? AudioManager
        if (manager == null) {
            Log.w(TAG, "No AudioManager - cannot share the microphone with other apps")
            return
        }
        try {
            manager.registerAudioRecordingCallback(
                recordingConfigCallback,
                Handler(Looper.getMainLooper()),
            )
            audioManager = manager
            Log.i(TAG, "Watching for other apps' recordings (microphone sharing enabled)")
            // Someone may already be recording before we start listening.
            onActiveRecordingsChanged(manager.activeRecordingConfigurations)
        } catch (t: Throwable) {
            Log.w(TAG, "Could not watch for other apps' recordings", t)
        }
    }

    private fun stopWatchingForOtherRecordings() {
        audioManager?.let {
            try {
                it.unregisterAudioRecordingCallback(recordingConfigCallback)
            } catch (t: Throwable) {
                Log.w(TAG, "Could not stop watching recordings", t)
            }
        }
        audioManager = null
        micReclaimJob?.cancel()
        micReclaimJob = null
    }

    /** The capture this listener holds, or null when it holds none. */
    private fun ourCaptureSessionId(): Int? = audioRecord?.audioSessionId

    /**
     * Every capture this app holds: this listener's and the STT engine's.
     *
     * The platform reports a recording by its session id alone, so any capture left out of
     * this set looks like another app's. Without the STT engine's id the listener stood
     * itself down whenever its own Whisper capture was running, and logged "another app is
     * recording" about itself (see `docs/wake-word-stt-investigation.md` §13).
     */
    private fun ourCaptureSessionIds(): Set<Int> = buildSet {
        audioRecord?.audioSessionId?.let { if (it != NO_CAPTURE_SESSION_ID) add(it) }
        val stt = sttEngine.captureSessionId
        if (stt != NO_CAPTURE_SESSION_ID) add(stt)
    }

    private fun toActiveRecording(config: AudioRecordingConfiguration) = ActiveRecording(
        clientAudioSessionId = config.clientAudioSessionId,
        // isClientSilenced() is API 29+; below that the flag is unavailable.
        isSilenced = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && config.isClientSilenced,
    )

    /**
     * The set of active recordings just changed. Let go of the microphone if someone
     * else wants it. Always called on the main thread.
     */
    private fun onActiveRecordingsChanged(configs: List<AudioRecordingConfiguration>) {
        val recordings = configs.map { toActiveRecording(it) }
        val ours = ourCaptureSessionIds()
        if (!shouldYieldMicrophone(recordings, ours, ourCaptureSessionId())) return

        if (!micYieldedToOtherApp) {
            Log.i(
                TAG,
                "Another app is recording (sessions=${recordings.map { it.clientAudioSessionId }}, " +
                    "ours=$ours) - releasing the microphone",
            )
            micYieldedToOtherApp = true
            serviceScope.launch { releaseMicForOtherApp() }
        }
        startMicReclaimLoop()
    }

    /** Give the microphone away: stop the listener and release the capture. */
    private suspend fun releaseMicForOtherApp() {
        listeningJob?.cancel()
        listeningJob = null
        releaseAudioRecord()
        try {
            wakeWordEngine.stopListening()
        } catch (t: Throwable) {
            Log.w(TAG, "Could not stop the wake word engine while yielding the mic", t)
        }
        Log.i(TAG, "Wake word paused - microphone handed to the other app")
        // If that app had already gone (or never appears again) no further callback is
        // coming, so make sure a reclaim is armed.
        if (micYieldedToOtherApp) startMicReclaimLoop()
    }

    /**
     * Poll until nobody else is recording, then arm the wake word again.
     *
     * A timer rather than a "they stopped" callback, because on some Android versions
     * another app's recording is not reported to us at all - we would otherwise never
     * learn that the microphone is free again. The check is only a list of a few small
     * objects every [MIC_RECLAIM_DELAY_MS], and only while we are standing down.
     */
    private fun startMicReclaimLoop() {
        if (micReclaimJob?.isActive == true) return
        micReclaimJob = serviceScope.launch {
            while (isActive) {
                delay(MIC_RECLAIM_DELAY_MS)
                if (anotherAppStillRecording()) {
                    Log.d(TAG, "Another app still has the microphone - staying off it")
                    continue
                }
                micYieldedToOtherApp = false
                micReclaimJob = null
                Log.i(TAG, "Microphone free again - re-arming the wake word")
                startListening()
                return@launch
            }
        }
    }

    /** True while a recording that is not ours is still active. */
    private fun anotherAppStillRecording(): Boolean {
        val manager = audioManager ?: return false
        return anotherAppIsRecording(
            manager.activeRecordingConfigurations.map { toActiveRecording(it) },
            ourCaptureSessionIds(),
        )
    }

    /**
     * Suspend the wake-word listener and release the microphone.
     *
     * The wake-word detector and the STT engine both open an AudioRecord on the same
     * input source. Holding two concurrent AudioRecord sessions makes the second one
     * receive attenuated/silent audio, which made Whisper hallucinate. So we must fully
     * give up the mic while the STT engine is capturing.
     */
    private suspend fun pauseWakeWordCapture() {
        Log.d(TAG, "Pausing wake word capture to hand the mic to STT")
        listeningJob?.cancel()
        listeningJob = null
        releaseAudioRecord()
        wakeWordEngine.stopListening()
    }

    /** Resume wake-word listening after STT has finished with the microphone. */
    private fun resumeWakeWordCapture() {
        if (micYieldedToOtherApp) {
            Log.d(TAG, "Not resuming wake word capture - another app has the microphone")
            return
        }
        Log.d(TAG, "Resuming wake word capture")
        // Forced: this is the end of the command, so the listener may re-arm even though
        // the STT engine has only just given the microphone back.
        startListening(force = true)
    }

    @Suppress("MissingPermission")
    private suspend fun captureAudio() {
        val minBufferSize = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            CHANNEL_CONFIG,
            AUDIO_FORMAT,
        )
        if (minBufferSize == AudioRecord.ERROR || minBufferSize == AudioRecord.ERROR_BAD_VALUE) {
            Log.e(TAG, "Invalid min buffer size: $minBufferSize")
            stopSelf()
            return
        }

        val bufferSize = maxOf(minBufferSize * 2, FRAME_SIZE * 2 * 2) // At least 2 frames

        // Constructing/starting an AudioRecord throws if the microphone is denied. That
        // happens when a microphone foreground service is created while the app is in the
        // background (e.g. the system restarting us after an LMK kill) - Android refuses
        // to hand over the microphone. Treat it as "unavailable" rather than crashing.
        val record = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                SAMPLE_RATE,
                CHANNEL_CONFIG,
                AUDIO_FORMAT,
                bufferSize,
            )
        } catch (t: Throwable) {
            Log.e(TAG, "Could not create AudioRecord - microphone unavailable", t)
            onMicrophoneUnavailable()
            return
        }

        if (record.state != AudioRecord.STATE_INITIALIZED) {
            Log.e(TAG, "AudioRecord failed to initialize")
            record.release()
            onMicrophoneUnavailable()
            return
        }

        try {
            record.startRecording()
        } catch (t: Throwable) {
            Log.e(TAG, "startRecording() failed - microphone unavailable", t)
            record.release()
            onMicrophoneUnavailable()
            return
        }

        // startRecording() can also succeed silently while the mic is denied; the
        // recording state is the honest signal.
        if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
            Log.e(
                TAG,
                "AudioRecord is not recording (state=${record.recordingState}) - microphone denied",
            )
            record.release()
            onMicrophoneUnavailable()
            return
        }

        audioRecord = record
        Log.i(TAG, "Audio capture started (16kHz, mono, 16-bit)")

        // The microphone is genuinely live now, so any "tap to resume" prompt is stale.
        WakeWordNotifications.cancelResumeNotification(this)

        val buffer = ShortArray(FRAME_SIZE)

        // Every exit path - a read error, a thrown exception, cancellation, or a normal
        // return - must give the microphone back. A capture left open here is what kept
        // the microphone busy for hours while the app sat idle.
        try {
            kotlinx.coroutines.coroutineScope {
                while (isActive) {
                    val read = record.read(buffer, 0, FRAME_SIZE)
                    if (read > 0) {
                        val samples = if (read == FRAME_SIZE) buffer else buffer.copyOf(read)

                        // Check quiet hours
                        if (wakeWordEngine.isInQuietHours()) {
                            continue
                        }

                        // Process audio
                        wakeWordEngine.processAudio(samples)

                        // Check for detection
                        if (wakeWordEngine.state.value == WakeWordState.DETECTED) {
                            onWakeWordDetected()
                            // Reset state back to LISTENING so we don't re-trigger
                            wakeWordEngine.startListening()
                        }
                    } else if (read < 0) {
                        Log.e(TAG, "AudioRecord read error: $read")
                        break
                    }
                }
            }
        } finally {
            if (audioRecord === record) audioRecord = null
            try {
                record.stop()
            } catch (e: Exception) {
                Log.w(TAG, "Error stopping audio record", e)
            }
            try {
                record.release()
            } catch (e: Exception) {
                Log.w(TAG, "Error releasing audio record", e)
            }
            Log.i(TAG, "Audio capture stopped - microphone released")
        }
    }

    private fun onWakeWordDetected() {
        val now = System.currentTimeMillis()
        if (now - lastDetectionTime < DETECTION_BACKOFF_MS) {
            Log.d(TAG, "Detection within backoff period, ignoring")
            return
        }
        lastDetectionTime = now
        // Armed before anything else: from here until the resume below, the microphone
        // belongs to this command and a second capture must not be opened.
        commandInFlight = true

        Log.i(TAG, "Wake word detected! Processing in background...")

        // Everything runs off the audio thread from here.
        serviceScope.launch {
            // Mark an active session so AppForegroundState keeps the STT model resident
            // while this headless process handles the command (it has no visible UI).
            AppForegroundState.beginActiveSession()
            try {
                // 1. Free the microphone from the wake-word listener. Holding two
                //    concurrent AudioRecord sessions on the same source starves the
                //    second one.
                pauseWakeWordCapture()

                try {
                    // 2. Load/warm the model *before* prompting, so no ~2.5 s load sits
                    //    between the beep and the start of the user's speech.
                    val modelDir = modelManager.getSttModelDir().absolutePath
                    val t0 = System.currentTimeMillis()
                    val warm = sttEngine.initialize(modelDir)
                    Log.i(
                        TAG,
                        "STT warm before prompt: $warm (took ${System.currentTimeMillis() - t0}ms)",
                    )
                    if (!warm) {
                        Log.e(TAG, "STT model unavailable - command cannot be processed")
                        ttsEngine.speak("Speech model not available")
                        return@launch
                    }

                    // 3. Subscribe to results *before* capture starts. The engine emits
                    //    the final result as processing completes, so subscribing late
                    //    races and misses it entirely.
                    val sessionStartMs = System.currentTimeMillis()
                    val finalTextDeferred = kotlinx.coroutines.CompletableDeferred<String?>()
                    val collectorJob = subscribeToSttResults(finalTextDeferred, sessionStartMs)

                    // 4. Start capturing, discarding the prompt tone that is about to
                    //    play through the speaker.
                    sttEngine.discardAudioUntil(
                        System.currentTimeMillis() + BEEP_DURATION_MS + BEEP_MARGIN_MS,
                    )
                    sttEngine.startListening()
                    Log.i(TAG, "Capture started; prompting user now")

                    // 5. Prompt only once the microphone is genuinely live.
                    vibrateForWakeWord()
                    playPromptTone()

                    processWakeWordCommand(finalTextDeferred, collectorJob)
                } finally {
                    // The main process's Room observer can't see writes from this process,
                    // so tell it to re-read the conversation history.
                    ConversationSync.notifyChanged(applicationContext)
                }
            } finally {
                // However this command ended - answered, cancelled, or thrown out of
                // pauseWakeWordCapture() - the microphone goes back to the listener.
                // Cleared *before* the resume, which would otherwise refuse itself.
                commandInFlight = false
                resumeWakeWordCapture()
                AppForegroundState.endActiveSession()
            }

            // Increase backoff after processing to prevent re-trigger
            lastDetectionTime = System.currentTimeMillis()
        }
    }

    /** Short vibration so the user knows the wake word registered. */
    private fun vibrateForWakeWord() {
        try {
            val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as android.os.Vibrator
            if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.O) {
                vibrator.vibrate(
                    android.os.VibrationEffect.createOneShot(
                        200,
                        android.os.VibrationEffect.DEFAULT_AMPLITUDE,
                    ),
                )
            } else {
                @Suppress("DEPRECATION")
                vibrator.vibrate(200)
            }
            Log.d(TAG, "Vibration triggered")
        } catch (e: Exception) {
            Log.w(TAG, "Could not vibrate", e)
        }
    }

    /**
     * Play the "speak now" tone.
     *
     * Called only after capture has started, so the prompt coincides with a live
     * microphone. The tone itself is excluded from the recording via
     * [SttEngine.discardAudioUntil].
     */
    private fun playPromptTone() {
        try {
            val toneGenerator = android.media.ToneGenerator(
                android.media.AudioManager.STREAM_MUSIC, 100,
            )
            toneGenerator.startTone(android.media.ToneGenerator.TONE_PROP_BEEP, BEEP_DURATION_MS.toInt())
            Thread.sleep(BEEP_DURATION_MS)
            toneGenerator.release()
            Log.i(TAG, "Beep played - microphone is live")
        } catch (e: Exception) {
            Log.w(TAG, "Could not play tone", e)
        }
    }

    /**
     * Subscribe to STT results into [deferred], ignoring anything emitted before
     * [sessionStartMs] (the results flow has replay=1 and can hand back a stale result
     * from a previous utterance).
     *
     * Must be called *before* capture starts - the engine emits the final result as
     * processing finishes, so a late subscriber races and misses it.
     */
    private fun subscribeToSttResults(
        deferred: kotlinx.coroutines.CompletableDeferred<String?>,
        sessionStartMs: Long,
    ): Job = serviceScope.launch {
        try {
            sttEngine.results.collect { result ->
                if (!result.isFinal) return@collect
                if (result.timestampMs > 0 && result.timestampMs < sessionStartMs) {
                    Log.d(TAG, "Ignoring stale replayed STT result: '${result.text}'")
                    return@collect
                }
                if (result.confidence > 0f && result.text.isNotBlank()) {
                    Log.d(TAG, "Wake-word STT result: '${result.text}'")
                    deferred.complete(result.text)
                } else if (!deferred.isCompleted) {
                    Log.d(TAG, "Wake-word STT final with no text: '${result.text}'")
                    deferred.complete(null)
                }
            }
        } catch (_: kotlinx.coroutines.CancellationException) {
            // Collector cancelled on completion - expected.
        }
    }

    /**
     * Runs the STT → Home Assistant → TTS pipeline for a detected wake word.
     *
     * Capture is already running and the result collector is already subscribed; the
     * model is already warm. Must be called inside an [AppForegroundState] active session
     * so the STT model is allowed to stay loaded for the duration.
     */
    private suspend fun processWakeWordCommand(
        finalTextDeferred: kotlinx.coroutines.CompletableDeferred<String?>,
        collectorJob: Job,
    ) {
        try {
                // Configure HA client if needed
                if (!haClient.isConfigured) {
                    val config = connectionRepository.getConnectionConfig()
                    if (config != null) {
                        haClient.configure(config.url, config.token)
                    } else {
                        Log.e(TAG, "No HA connection configured")
                        ttsEngine.speak("Home Assistant not configured")
                        return
                    }
                }


                // Capture was already started (before the prompt tone) so the microphone
                // was live from the moment the user heard the beep.
                Log.d(TAG, "Awaiting speech (capture already running)")

                // Wait for the STT to finish (it stops on silence or manual stop).
                // Poll the state until it's no longer LISTENING.
                val maxListenMs = 15000L // 15 second max
                val startTime = System.currentTimeMillis()
                while (sttEngine.state.value == uk.org.retallack.jarvis.voice.stt.SttState.LISTENING ||
                    sttEngine.state.value == uk.org.retallack.jarvis.voice.stt.SttState.PROCESSING) {
                    kotlinx.coroutines.delay(200)
                    if (System.currentTimeMillis() - startTime > maxListenMs) {
                        Log.w(TAG, "STT timeout, forcing stop")
                        sttEngine.stopListening()
                        break
                    }
                }

                // Now wait for the result (already being collected from before listening).
                val finalText: String? = try {
                    kotlinx.coroutines.withTimeout(10000L) {
                        finalTextDeferred.await()
                    }
                } catch (e: kotlinx.coroutines.TimeoutCancellationException) {
                    Log.d(TAG, "Timed out waiting for STT result")
                    null
                } finally {
                    collectorJob.cancel()
                }

                val recognisedText = finalText
                if (recognisedText.isNullOrBlank()) {
                    Log.d(TAG, "No speech detected after wake word")
                    ttsEngine.speak("I didn't catch that")
                    return
                }

                // Clean and process command
                val cleanedText = recognisedText.trim()
                    .removeSuffix(".").removeSuffix(",")
                    .removeSuffix("!").removeSuffix("?")
                    .trim().lowercase()
                    // Remove "hey jarvis" from the beginning if whisper captured it
                    .removePrefix("hey jarvis,").removePrefix("hey jarvis")
                    .trim()

                // Filter out Whisper artifacts (silence markers, sound effects)
                if (cleanedText.isBlank() || cleanedText.startsWith("[") || cleanedText.startsWith("(")) {
                    Log.d(TAG, "Filtered out non-speech: '$cleanedText'")
                    ttsEngine.speak("I didn't catch that. Please try again after the beep.")
                    return
                }

                Log.i(TAG, "Processing command: '$cleanedText'")

                // Save user message to chat
                messageDao.insert(uk.org.retallack.jarvis.data.db.entity.ConversationMessageDb(
                    text = cleanedText, isUser = true
                ))
                // Show it in the UI immediately, before the slower HA round-trip.
                ConversationSync.notifyChanged(applicationContext)

                // Send to HA
                val result = conversationRepository.processText(cleanedText)

                when (result) {
                    is uk.org.retallack.jarvis.data.repository.ConversationResult.Success -> {
                        val responseText = uk.org.retallack.jarvis.data.ha.model.VerboseResponseBuilder.build(result.response)
                        Log.i(TAG, "HA response: '$responseText'")
                        // Save response to chat
                        messageDao.insert(uk.org.retallack.jarvis.data.db.entity.ConversationMessageDb(
                            text = responseText, isUser = false
                        ))
                        ttsEngine.speak(responseText)
                    }
                    is uk.org.retallack.jarvis.data.repository.ConversationResult.Error -> {
                        val errorText = when (result.error) {
                            is uk.org.retallack.jarvis.data.repository.ConversationError.NotConnected ->
                                "Not connected to Home Assistant"
                            is uk.org.retallack.jarvis.data.repository.ConversationError.NoValidTargets ->
                                "No matching devices found"
                            is uk.org.retallack.jarvis.data.repository.ConversationError.NoIntentMatch ->
                                "Command not understood"
                            is uk.org.retallack.jarvis.data.repository.ConversationError.HaError ->
                                "Error from Home Assistant"
                            is uk.org.retallack.jarvis.data.repository.ConversationError.NetworkError ->
                                "Connection error"
                        }
                        Log.w(TAG, "HA error: $errorText")
                        // Save error to chat
                        messageDao.insert(uk.org.retallack.jarvis.data.db.entity.ConversationMessageDb(
                            text = errorText, isUser = false, isError = true
                        ))
                        ttsEngine.speak(errorText)
                    }
                }
            } catch (e: Exception) {
                Log.e(TAG, "Error processing wake word command", e)
                try { ttsEngine.speak("Sorry, something went wrong") } catch (_: Exception) {}
            }
    }

    private fun wakeScreen() {
        val powerManager = getSystemService(Context.POWER_SERVICE) as PowerManager
        if (!powerManager.isInteractive) {
            @Suppress("DEPRECATION")
            val wl = powerManager.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or
                    PowerManager.ACQUIRE_CAUSES_WAKEUP or
                    PowerManager.ON_AFTER_RELEASE,
                "$TAG:WakeWordDetection",
            )
            wl.acquire(3000L) // 3 seconds to turn screen on
            wakeLock = wl
        }
    }

    private fun releaseWakeLock() {
        wakeLock?.let {
            if (it.isHeld) {
                it.release()
            }
        }
        wakeLock = null
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                NOTIFICATION_CHANNEL_ID,
                "Wake Word Listening",
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = "Notification shown while listening for \"Hey Jarvis\""
                setShowBadge(false)
                setSound(null, null)
            }
            val manager = getSystemService(NotificationManager::class.java)
            manager.createNotificationChannel(channel)
        }
    }

    private fun createNotification(): Notification {
        // Tap notification to open app
        val launchIntent = packageManager.getLaunchIntentForPackage(packageName)
        val contentIntent = PendingIntent.getActivity(
            this,
            0,
            launchIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

        // Stop action
        val stopIntent = Intent(this, WakeWordService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPendingIntent = PendingIntent.getService(
            this,
            1,
            stopIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

        return NotificationCompat.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setContentTitle("JarvisHA")
            .setContentText("Listening for \"Hey Jarvis\"…")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentIntent(contentIntent)
            .setOngoing(true)
            .addAction(
                android.R.drawable.ic_menu_close_clear_cancel,
                "Stop",
                stopPendingIntent,
            )
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .build()
    }
}
