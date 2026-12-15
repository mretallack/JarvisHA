package uk.org.retallack.jarvis.ui

import android.content.Intent
import android.os.Bundle
import android.util.Log
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Home
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import dagger.hilt.android.AndroidEntryPoint
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.launch
import javax.inject.Inject
import uk.org.retallack.jarvis.ui.entities.EntitiesScreen
import uk.org.retallack.jarvis.ui.entities.EntityDetailScreen
import uk.org.retallack.jarvis.ui.navigation.Routes
import uk.org.retallack.jarvis.ui.settings.SettingsScreen
import uk.org.retallack.jarvis.ui.setup.SetupWizardNavHost
import uk.org.retallack.jarvis.ui.theme.JarvisTheme
import uk.org.retallack.jarvis.ui.voice.VoiceScreen
import uk.org.retallack.jarvis.voice.wakeword.WakeWordNotifications
import uk.org.retallack.jarvis.voice.wakeword.WakeWordPreferences
import uk.org.retallack.jarvis.voice.wakeword.WakeWordService

@AndroidEntryPoint
class MainActivity : ComponentActivity() {

    private val viewModel: MainViewModel by viewModels()

    @Inject
    lateinit var wakeWordPreferences: WakeWordPreferences

    companion object {
        private const val TAG = "MainActivity"
        // Shared state that the composable can observe
        val wakeWordTriggered = kotlinx.coroutines.flow.MutableStateFlow(false)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        when (intent?.action) {
            WakeWordService.ACTION_WAKE_WORD -> {
                Log.i(TAG, "Started by wake word detection")
                wakeWordTriggered.value = true
            }
            // Launched by the phone's assist gesture (corner swipe / long-press home).
            // Same effect as the wake word: open the voice screen already listening.
            Intent.ACTION_ASSIST -> {
                Log.i(TAG, "Started by assist gesture")
                wakeWordTriggered.value = true
            }
        }

        setContent {
            JarvisApp()
        }
    }

    override fun onStart() {
        super.onStart()
        // Returning to foreground: re-warm the STT model if it was released.
        viewModel.onAppForegroundStateChanged(true)

        // Arm the wake-word listener from a foreground (visible-activity) context.
        //
        // Android 14+ denies microphone access to a microphone foreground service that
        // is started while the app is in the background, so this is the only reliable
        // place to (re)start it - including after a reboot, where the boot receiver can
        // only post a "tap to resume" prompt. Starting it here is idempotent: if the
        // listener is already running, onStartCommand simply re-delivers and returns.
        lifecycleScope.launch {
            try {
                if (wakeWordPreferences.getEnabled()) {
                    WakeWordService.start(this@MainActivity)
                    WakeWordNotifications.cancelResumeNotification(this@MainActivity)
                }
            } catch (_: Exception) {
                // Don't crash the UI if DataStore isn't available yet.
            }
        }
    }

    override fun onStop() {
        super.onStop()
        // Leaving the foreground: drop the Whisper model so this process stays
        // lightweight and is less likely to be killed by the OS.
        viewModel.onAppForegroundStateChanged(false)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        when (intent.action) {
            WakeWordService.ACTION_WAKE_WORD -> {
                Log.i(TAG, "Wake word intent received (onNewIntent)")
                wakeWordTriggered.value = true
            }
            Intent.ACTION_ASSIST -> {
                Log.i(TAG, "Assist intent received (onNewIntent)")
                wakeWordTriggered.value = true
            }
        }
    }
}

@Composable
fun JarvisApp(
    viewModel: MainViewModel = hiltViewModel(),
) {
    val isSetupComplete by viewModel.isSetupComplete.collectAsState()
    val themeMode by viewModel.themeMode.collectAsState()
    val navController = rememberNavController()
    var showWizard by remember { mutableStateOf(false) }
    val wakeWordTriggered by MainActivity.wakeWordTriggered.collectAsState()

    JarvisTheme(themeMode = themeMode) {
        if (!isSetupComplete || showWizard) {
            SetupWizardNavHost(
                onSetupComplete = {
                    viewModel.markSetupComplete()
                    showWizard = false
                },
            )
        } else {
            MainScreen(
                navController = navController,
                onRerunWizard = { showWizard = true },
                autoStartListening = wakeWordTriggered,
            )
        }
    }
}

@Composable
fun MainScreen(
    navController: NavHostController,
    onRerunWizard: () -> Unit = {},
    autoStartListening: Boolean = false,
    modifier: Modifier = Modifier,
) {
    val navBackStackEntry by navController.currentBackStackEntryAsState()
    val currentRoute = navBackStackEntry?.destination?.route

    // When launched by wake word, navigate to Voice tab and start listening
    LaunchedEffect(autoStartListening) {
        if (autoStartListening) {
            if (currentRoute != Routes.VOICE_TAB) {
                navController.navigate(Routes.VOICE_TAB) {
                    popUpTo(Routes.VOICE_TAB) { inclusive = true }
                }
            }
        }
    }

    Scaffold(
        modifier = modifier.fillMaxSize(),
        bottomBar = {
            if (currentRoute in listOf(Routes.VOICE_TAB, Routes.ENTITIES_TAB, Routes.SETTINGS_TAB)) {
                NavigationBar {
                    NavigationBarItem(
                        selected = currentRoute == Routes.VOICE_TAB,
                        onClick = {
                            navController.navigate(Routes.VOICE_TAB) {
                                popUpTo(Routes.VOICE_TAB) { inclusive = true }
                            }
                        },
                        icon = { Icon(Icons.Filled.Mic, contentDescription = "Voice") },
                        label = { Text("Voice") },
                    )
                    NavigationBarItem(
                        selected = currentRoute == Routes.ENTITIES_TAB,
                        onClick = {
                            navController.navigate(Routes.ENTITIES_TAB) {
                                popUpTo(Routes.VOICE_TAB)
                            }
                        },
                        icon = { Icon(Icons.Filled.Home, contentDescription = "Entities") },
                        label = { Text("Entities") },
                    )
                    NavigationBarItem(
                        selected = currentRoute == Routes.SETTINGS_TAB,
                        onClick = {
                            navController.navigate(Routes.SETTINGS_TAB) {
                                popUpTo(Routes.VOICE_TAB)
                            }
                        },
                        icon = { Icon(Icons.Filled.Settings, contentDescription = "Settings") },
                        label = { Text("Settings") },
                    )
                }
            }
        },
    ) { innerPadding ->
        NavHost(
            navController = navController,
            startDestination = Routes.VOICE_TAB,
            modifier = Modifier.padding(innerPadding),
        ) {
            composable(Routes.VOICE_TAB) {
                VoiceScreen(
                    autoStartListening = autoStartListening,
                    onEntityClick = { entityId ->
                        navController.navigate(Routes.entityDetail(entityId))
                    },
                )
            }
            composable(Routes.ENTITIES_TAB) {
                EntitiesScreen(
                    onEntityClick = { entityId ->
                        navController.navigate(Routes.entityDetail(entityId))
                    },
                )
            }
            composable(Routes.SETTINGS_TAB) {
                SettingsScreen(onRerunWizard = onRerunWizard)
            }
            composable(Routes.ENTITY_DETAIL) { backStackEntry ->
                val entityId = backStackEntry.arguments?.getString("entityId") ?: ""
                EntityDetailScreen(entityId = entityId)
            }
        }
    }
}
