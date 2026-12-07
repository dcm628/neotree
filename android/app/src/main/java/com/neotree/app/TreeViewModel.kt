package com.neotree.app

import android.app.Application
import android.content.Context
import androidx.compose.ui.graphics.Color
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.neotree.app.net.AckStatus
import com.neotree.app.net.EffectInfo
import com.neotree.app.net.EffectModes
import com.neotree.app.net.EffectSection
import com.neotree.app.net.FxSectionData
import com.neotree.app.net.FxSectionSchema
import com.neotree.app.net.ModeCatalog
import com.neotree.app.net.ParamValue
import com.neotree.app.net.PosixTimeZone
import com.neotree.app.net.EventInfo
import com.neotree.app.net.TimerInfo
import com.neotree.app.net.TreeSchedule
import com.neotree.app.net.Rgb
import com.neotree.app.net.SceneState
import com.neotree.app.net.TreeLibrary
import com.neotree.app.net.TreeConnection
import com.neotree.app.net.TreeDiscovery
import com.neotree.app.net.TreeProtocol
import com.neotree.app.net.TreeStatus
import com.neotree.app.render.DarkFrameSource
import com.neotree.app.render.LedFrameSource
import com.neotree.app.render.LedLayout
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.firstOrNull
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.io.File

/** What the Paint picker applies to. */
enum class PaintTarget { NONE, FILL, REGION }

/**
 * A picker's color: hue 0-360, saturation 0-1, brightness 0-1. No power
 * limit on brightness: the tree's supply measured 221W at the wall with all
 * 1000 LEDs full white (2026-09-24).
 */
data class PickerColor(val hue: Float, val saturation: Float, val brightness: Float) {
    /** Hue + saturation at full value - what the UI shows as "the color". */
    fun display(): Color = Color.hsv(hue, saturation, 1f)

    fun toRgb(): Rgb {
        val c = display()
        return Rgb((c.red * 255).toInt(), (c.green * 255).toInt(), (c.blue * 255).toInt()).scaled(brightness)
    }

    /**
     * Same brightness, hue/saturation taken from a preset. White keeps the
     * current hue (its own is meaningless) so the wheel thumb doesn't jump.
     */
    fun withPreset(preset: Color): PickerColor {
        val hsv = FloatArray(3)
        android.graphics.Color.colorToHSV(
            android.graphics.Color.rgb((preset.red * 255).toInt(), (preset.green * 255).toInt(), (preset.blue * 255).toInt()),
            hsv,
        )
        return if (hsv[1] < 0.1f) copy(saturation = 0f) else copy(hue = hsv[0], saturation = hsv[1])
    }
}

data class RegionSettings(
    val heightMinMm: Float = 0f,
    val heightMaxMm: Float = 2000f,
    val angleMinDeg: Float = 0f,
    val angleMaxDeg: Float = 360f,
    val clearOutside: Boolean = true,
)

class TreeViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("neotree", Context.MODE_PRIVATE)
    private val discovery = TreeDiscovery(app)
    val connection = TreeConnection(viewModelScope)

    // Two independent pickers: Background always sets every LED's base color;
    // Paint sets the overlay, on the whole tree (FILL) or a region (REGION).
    private val _background = MutableStateFlow(loadColor("bg", PickerColor(30f, 0.9f, 1f)))
    val background: StateFlow<PickerColor> = _background.asStateFlow()
    private val _paint = MutableStateFlow(loadColor("paint", PickerColor(120f, 1f, 1f)))
    val paint: StateFlow<PickerColor> = _paint.asStateFlow()
    private val _paintTarget = MutableStateFlow(PaintTarget.NONE)
    val paintTarget: StateFlow<PaintTarget> = _paintTarget.asStateFlow()
    private val _region = MutableStateFlow(RegionSettings())
    val region: StateFlow<RegionSettings> = _region.asStateFlow()
    private val _status = MutableStateFlow("")
    val status: StateFlow<String> = _status.asStateFlow()
    private val _manualHost = MutableStateFlow(prefs.getString("manual_host", "") ?: "")
    val manualHost: StateFlow<String> = _manualHost.asStateFlow()

    // Global lights on/off as last known: from the tree's greeting on
    // connect, then from this phone's own toggles.
    private val _lightsOn = MutableStateFlow(true)
    val lightsOn: StateFlow<Boolean> = _lightsOn.asStateFlow()

    // Picker drags produce far more updates than the tree needs; conflated
    // channels keep only the newest pending one per picker, so the tree
    // always catches up to where the finger is instead of replaying every step.
    private val backgroundLive = Channel<ByteArray>(Channel.CONFLATED)

    init {
        // Each connection: the phone's time, a fallback for when the tree
        // can't reach its time servers. (Not its time zone: that's where the
        // tree is, set on purpose from the Debug page - a phone back from a
        // trip mustn't move it.)
        viewModelScope.launch {
            connection.state.collect { s ->
                if (s is TreeConnection.State.Connected) {
                    connection.send(TreeProtocol.timeSet(System.currentTimeMillis()))
                }
            }
        }
    }
    private val paintLive = Channel<ByteArray>(Channel.CONFLATED)
    private var connectJob: Job? = null
    private var foreground = false

    init {
        // Lights re-checked at send time: an update still pending when the
        // lights are switched off must not change the colors being preserved.
        for (channel in listOf(backgroundLive, paintLive)) {
            viewModelScope.launch {
                for (message in channel) if (_lightsOn.value) connection.send(message)
            }
        }
        viewModelScope.launch {
            connection.state.collect { s ->
                if (s is TreeConnection.State.Connected && s.lightsOn != null) _lightsOn.value = s.lightsOn
                // Every connect: the modes may have changed with a firmware
                // update, and the scene and library are pushed from then on.
                if (s is TreeConnection.State.Connected) {
                    launch {
                        connection.send(TreeProtocol.describe())
                        connection.send(TreeProtocol.subscribe())
                    }
                }
            }
        }
        viewModelScope.launch {
            connection.status.collect { trackRates(it) }
        }
    }

    // ---- connection ----

    /** Called when the app comes to the foreground: (re)connect and stay connected. */
    fun onForeground() {
        foreground = true
        if (connectJob?.isActive != true) {
            connectJob = viewModelScope.launch { connectLoop() }
        }
        updatePolling()
    }

    /** Called when the app is backgrounded: free this phone's slot on the tree. */
    fun onBackground() {
        foreground = false
        updatePolling()
        connectJob?.cancel()
        connection.close()
    }

    fun reconnectNow() {
        connectJob?.cancel()
        connection.close()
        onForeground()
    }

    fun setManualHost(host: String) {
        _manualHost.value = host.trim()
        prefs.edit().putString("manual_host", host.trim()).apply()
    }

    private suspend fun connectLoop() {
        while (foreground) {
            if (connection.state.value !is TreeConnection.State.Connected) {
                connectOnce()
            }
            // Reconnect promptly after a drop; poll gently otherwise.
            delay(if (connection.state.value is TreeConnection.State.Connected) 1000 else 3000)
        }
    }

    // Order: a typed-in address wins; else service discovery; else the last
    // address that worked; else the mDNS hostname.
    private suspend fun connectOnce() {
        val manual = _manualHost.value
        if (manual.isNotEmpty()) {
            connection.connect(manual)
            return
        }
        _status.value = "Looking for the tree…"
        val found = withTimeoutOrNull(DISCOVERY_TIMEOUT_MS) {
            runCatching { discovery.discover().firstOrNull() }.getOrNull()
        }
        if (found != null && connection.connect(found.host, found.port)) {
            prefs.edit().putString("last_host", found.host).apply()
            _status.value = ""
            return
        }
        val candidates = listOfNotNull(prefs.getString("last_host", null), "neotree.local").distinct()
        for (host in candidates) {
            if (connection.connect(host)) {
                prefs.edit().putString("last_host", host).apply()
                _status.value = ""
                return
            }
        }
        _status.value = "Couldn't find the tree on this WiFi"
    }

    // ---- lights ----

    fun setLights(on: Boolean) {
        // Flip immediately (not on ACK) so live updates stop the moment
        // "off" is tapped; revert if the tree didn't take it.
        val previous = _lightsOn.value
        _lightsOn.value = on
        viewModelScope.launch {
            val status = connection.send(TreeProtocol.treeOutput(on))
            if (status != AckStatus.QUEUED) _lightsOn.value = previous
            _status.value = when (status) {
                AckStatus.QUEUED -> if (on) "Lights on ✓" else "Lights off ✓"
                null -> "Not connected to the tree"
                else -> "Lights: tree rejected the command (older firmware?)"
            }
        }
    }

    // While the lights are off, nothing on this phone changes the tree's
    // colors, so turning them back on restores exactly what was showing.
    // The pickers still move (to choose a color in advance); they just
    // don't send.
    private fun lightsOffBlocks(): Boolean {
        if (_lightsOn.value) return false
        _status.value = "Lights are off – turn them on to change colors"
        return true
    }

    // ---- background picker: always the base color, applied live ----

    fun setBackgroundColor(value: PickerColor) {
        _background.value = value
        saveColor("bg", value)
        if (_lightsOn.value) backgroundLive.trySend(TreeProtocol.baseAll(value.toRgb()))
    }

    fun applyBackground() {
        if (lightsOffBlocks()) return
        sendNow("Background set", TreeProtocol.baseAll(_background.value.toRgb()))
    }

    // ---- paint picker: the overlay, on the whole tree or a region ----

    fun setPaintColor(value: PickerColor) {
        _paint.value = value
        saveColor("paint", value)
        reapplyPaint()
    }

    fun setRegion(value: RegionSettings) {
        _region.value = value
        if (_paintTarget.value == PaintTarget.REGION) reapplyPaint()
    }

    fun paintFill() = applyPaint(PaintTarget.FILL, "Tree filled")
    fun paintRegion() = applyPaint(PaintTarget.REGION, "Region painted")

    private fun applyPaint(target: PaintTarget, label: String) {
        if (lightsOffBlocks()) return
        _paintTarget.value = target
        sendNow(label, paintMessage(target) ?: return)
    }

    private fun reapplyPaint() {
        if (!_lightsOn.value) return
        paintLive.trySend(paintMessage(_paintTarget.value) ?: return)
    }

    private fun paintMessage(target: PaintTarget): ByteArray? {
        val c = _paint.value.toRgb()
        return when (target) {
            PaintTarget.FILL -> TreeProtocol.fillAll(c)
            PaintTarget.REGION -> {
                val r = _region.value
                TreeProtocol.volumeCylindrical(
                    zMinMm = r.heightMinMm.toInt(), zMaxMm = r.heightMaxMm.toInt(),
                    radiusMinMm = 0, radiusMaxMm = UNLIMITED_RADIUS_MM,
                    angleMinCdeg = (r.angleMinDeg * 100).toInt(), angleMaxCdeg = (r.angleMaxDeg * 100).toInt(),
                    c = c, clearOutside = r.clearOutside,
                )
            }
            PaintTarget.NONE -> null
        }
    }

    // ---- single LED (advanced), in the paint color ----

    fun setSingleLed(index: Int) {
        if (lightsOffBlocks()) return
        sendNow("LED $index", TreeProtocol.singleLed(index, _paint.value.toRgb()))
    }

    fun clearSingleLed(index: Int) {
        if (lightsOffBlocks()) return
        sendNow("LED $index cleared", TreeProtocol.singleLed(index, Rgb.BLACK))
    }

    // ---- debug page ----

    /** Rates worked out from the change in the tree's counters between two STATUS replies. */
    data class DebugRates(val fps: Double, val core1LoopsPerSec: Double)

    private val _debugRates = MutableStateFlow<DebugRates?>(null)
    val debugRates: StateFlow<DebugRates?> = _debugRates.asStateFlow()
    private var previousStatus: TreeStatus? = null
    private var debugVisible = false
    private var pollJob: Job? = null

    private fun trackRates(s: TreeStatus?) {
        val prev = previousStatus
        previousStatus = s
        if (s == null || prev == null) return
        val dtSec = (s.json.optLong("uptime_ms") - prev.json.optLong("uptime_ms")) / 1000.0
        // A reboot resets the counters (uptime goes backwards) - wait for the next pair.
        if (dtSec <= 0.0) return
        val frames = s.json.optJSONObject("led")?.optLong("frames") ?: return
        val prevFrames = prev.json.optJSONObject("led")?.optLong("frames") ?: return
        val loops = s.json.optLong("core1_loops") - prev.json.optLong("core1_loops")
        _debugRates.value = DebugRates((frames - prevFrames) / dtSec, loops / dtSec)
    }

    /** The debug page polls STATUS once a second while it's on screen (and the app is). */
    fun setDebugVisible(visible: Boolean) {
        debugVisible = visible
        updatePolling()
    }

    private fun updatePolling() {
        if (debugVisible && foreground) {
            if (pollJob?.isActive != true) {
                pollJob = viewModelScope.launch {
                    while (true) {
                        if (connection.state.value is TreeConnection.State.Connected) {
                            connection.send(TreeProtocol.statusRequest())
                        }
                        delay(STATUS_POLL_MS)
                    }
                }
            }
        } else {
            pollJob?.cancel()
            pollJob = null
        }
    }

    fun ping() {
        viewModelScope.launch {
            val started = System.nanoTime()
            val status = connection.send(TreeProtocol.noop())
            val ms = (System.nanoTime() - started) / 1_000_000
            _status.value = if (status == AckStatus.QUEUED) "Ping: ${ms}ms round trip" else "Ping failed"
        }
    }

    fun rebootTree() = sendNow("Reboot", TreeProtocol.reboot())

    /** The phone's time zone as a POSIX rule (null if it can't be expressed). */
    val phoneTimeZone: String? = runCatching { PosixTimeZone.of() }.getOrNull()

    /** Gives the tree this phone's time zone (stored on the tree). */
    fun setTreeTimeZone() {
        val rule = phoneTimeZone ?: return
        sendNow("Tree time zone $rule", TreeProtocol.timeZone(rule))
    }
    fun reconnectTreeWifi() = sendNow("WiFi reconnect", TreeProtocol.wifiReconnect())
    fun runDemo(id: Int) = sendNow("Demo ${TreeProtocol.DEMOS.getOrElse(id) { "$id" }}", TreeProtocol.demo(id))

    /** Lights strings 1-4 dim red/green/blue/white - checks string order, shows glitches. */
    fun runStringTest() {
        if (lightsOffBlocks()) return
        viewModelScope.launch {
            val messages = TreeProtocol.stringTestPattern()
            var ok = 0
            for (m in messages) {
                if (connection.send(m) == AckStatus.QUEUED) ok++ else break
            }
            _status.value = "String test: $ok of ${messages.size} messages sent"
        }
    }

    // ---- modes page ----

    /** The tree's modes (with the custom effects) and presets - null until its DESCRIBE reply arrives. */
    val catalog: StateFlow<ModeCatalog?> by lazy {
        combine(connection.catalog, connection.library, scene) { c, lib, live ->
            c?.withEffects(lib?.effects ?: emptyList(), live?.scene?.draft)
        }.stateIn(viewModelScope, SharingStarted.Eagerly, null)
    }

    /** The running scene and when the tree reported it (its ages and a show's time left are as of then). */
    data class LiveScene(val scene: SceneState, val atMs: Long)

    /**
     * The running scene: pushed by the tree on every change, or from a
     * STATUS reply (the debug page's polling) if that's newer.
     */
    val scene: StateFlow<LiveScene?> = combine(connection.scene, connection.status) { pushed, status ->
        val polled = status?.let { s -> SceneState.parse(s.json.optJSONObject("scene"))?.let { LiveScene(it, s.receivedAtMs) } }
        val fromPush = pushed?.let { LiveScene(it.scene, it.receivedAtMs) }
        listOfNotNull(fromPush, polled).maxByOrNull { it.atMs }
    }.stateIn(viewModelScope, SharingStarted.Eagerly, null)

    /** Presets, shows, the base scene and the startup show (pushed by the tree). */
    val library: StateFlow<TreeLibrary?> get() = connection.library

    /** The Play tab: this phone's brush and balls (direct control). */
    val play = PlayController(viewModelScope, connection, scene) { _status.value = it }

    /**
     * Parameter values this phone just set, keyed by (slot, mode index, param),
     * shown instead of the tree's until the next STATUS can catch up - so a
     * slider doesn't jump back while it's being dragged.
     */
    data class ParamKey(val slot: Int, val mode: Int, val param: Int)
    private data class ParamEdit(val value: ParamValue, val atMs: Long)
    private val _paramEdits = MutableStateFlow<Map<ParamKey, ParamEdit>>(emptyMap())

    /** The modes page needs no polling - the tree pushes changes - just the catalog and library once. */
    fun setModesVisible(visible: Boolean) {
        if (!visible || connection.state.value !is TreeConnection.State.Connected) return
        viewModelScope.launch {
            if (connection.catalog.value == null) connection.send(TreeProtocol.describe())
            if (connection.library.value == null) connection.send(TreeProtocol.library())
        }
    }

    /** The value to show for a parameter: this phone's recent edit, else the tree's. */
    fun paramValue(key: ParamKey, fromTree: ParamValue?, default: ParamValue): ParamValue {
        val edit = _paramEdits.value[key]
        if (edit != null && System.currentTimeMillis() - edit.atMs < PARAM_EDIT_HOLD_MS) return edit.value
        return fromTree ?: default
    }

    /** Recomposes the modes page when edits change. */
    val paramEdits: StateFlow<Map<ParamKey, *>> get() = _paramEdits

    fun applyPreset(index: Int) {
        val name = connection.library.value?.presets?.getOrNull(index)?.name ?: "Preset $index"
        sendThenRefresh(name, TreeProtocol.preset(index))
    }

    /** Lifecycle: after [durationSec] / [cycles] (0 = never), [policy]; chain goes to mode [nextMode]. */
    fun setLifecycle(slot: Int, durationSec: Int, cycles: Int, policy: TreeProtocol.EndPolicy, nextMode: Int) =
        sendThenRefresh("Slot ${slot + 1}: when it ends", TreeProtocol.slotLife(slot, durationSec, cycles, policy, nextMode))

    // ---- library ----

    /** Why a name can't be used for a new user preset / show, or null if it can. */
    fun presetNameProblem(name: String): String? {
        val lib = connection.library.value ?: return "The tree's library hasn't arrived yet"
        val n = name.trim()
        val existing = lib.presets.firstOrNull { it.name == n }
        return when {
            n.isEmpty() -> "Give it a name"
            existing != null && !existing.user -> "That's a built-in scene's name"
            existing == null && lib.presets.count { it.user } >= TreeProtocol.MAX_USER_PRESETS -> "The tree holds ${TreeProtocol.MAX_USER_PRESETS} saved scenes - delete one first"
            else -> null
        }
    }

    fun showNameProblem(name: String): String? {
        val lib = connection.library.value ?: return "The tree's library hasn't arrived yet"
        val n = name.trim()
        val existing = lib.shows.firstOrNull { it.name == n }
        return when {
            n.isEmpty() -> "Give it a name"
            existing != null && !existing.user -> "That's a built-in show's name"
            existing == null && lib.shows.count { it.user } >= TreeProtocol.MAX_USER_SHOWS -> "The tree holds ${TreeProtocol.MAX_USER_SHOWS} shows - delete one first"
            else -> null
        }
    }

    /** Saves what's running as a preset. Confirmed once the tree's library shows it (it stores it in flash). */
    fun savePreset(name: String) {
        val n = name.trim()
        sendThenConfirm("Saved \"$n\"", TreeProtocol.savePreset(n)) { lib -> lib.presets.any { it.user && it.name == TreeProtocol.storedName(n) } }
    }

    fun deletePreset(index: Int) = sendThenRefresh("Scene deleted", TreeProtocol.deletePreset(index))

    fun saveAsBase() = sendThenRefresh("This is now the base scene", TreeProtocol.saveAsBase())
    fun resetBase() = sendThenRefresh("Base scene back to Colors", TreeProtocol.resetBase())

    fun saveShow(name: String, entries: List<Pair<Int, Int>>, loop: Boolean, shuffle: Boolean) {
        val n = name.trim()
        sendThenConfirm("Saved show \"$n\"", TreeProtocol.saveShow(n, entries, loop, shuffle)) { lib ->
            lib.shows.any { it.user && it.name == TreeProtocol.storedName(n) }
        }
    }

    fun deleteShow(index: Int) = sendThenRefresh("Show deleted", TreeProtocol.deleteShow(index))

    fun playShow(index: Int) {
        val name = connection.library.value?.shows?.getOrNull(index)?.name ?: "Show"
        sendThenRefresh("Playing $name", TreeProtocol.playShow(index))
    }

    fun stopShow() = sendThenRefresh("Show stopped", TreeProtocol.playShow(-1))

    /** The show to play at power-up, -1 for none. */
    fun setBootShow(index: Int) =
        sendThenRefresh(if (index < 0) "No show at power-up" else "Plays at power-up", TreeProtocol.bootShow(index))

    /** Starts a mode in a slot (fading between them), or empties it (mode -1). */
    fun setSlotMode(slot: Int, mode: Int) {
        val name = catalog.value?.mode(mode)?.name ?: "Empty"
        sendThenRefresh("Slot ${slot + 1}: $name", TreeProtocol.slotSet(slot, mode, fade = true))
    }

    /** Ends a slot's mode the way its lifecycle says (a lone mode reverts to the base scene). */
    fun endSlot(slot: Int) = sendThenRefresh("Slot ${slot + 1} ended", TreeProtocol.slotEnd(slot, TreeProtocol.SlotEnd.END))

    fun revertScene() = sendThenRefresh("Back to the base scene", TreeProtocol.revertScene())

    /**
     * Sets a parameter live. Slider drags make far more changes than the tree
     * needs, so only the newest pending value per parameter is sent.
     */
    fun setParam(key: ParamKey, value: ParamValue) {
        _paramEdits.update { it + (key to ParamEdit(value, System.currentTimeMillis())) }
        viewModelScope.launch {
            pendingParamsLock.withLock { pendingParams[key] = value }
            paramWake.trySend(Unit)
        }
    }

    private val pendingParams = LinkedHashMap<ParamKey, ParamValue>()
    private val pendingParamsLock = Mutex()
    private val paramWake = Channel<Unit>(Channel.CONFLATED)

    init {
        viewModelScope.launch {
            while (true) {
                paramWake.receive()
                while (true) {
                    val next = pendingParamsLock.withLock {
                        val first = pendingParams.entries.firstOrNull() ?: return@withLock null
                        pendingParams.remove(first.key)
                        first.key to first.value
                    } ?: break
                    val (key, v) = next
                    connection.send(TreeProtocol.paramSet(key.slot, key.param, v.number, v.color))
                }
            }
        }
    }

    // The tree pushes the scene and library when they change, so there's
    // nothing to refresh by hand.
    private fun sendThenRefresh(label: String, message: ByteArray) {
        viewModelScope.launch {
            _status.value = when (connection.send(message)) {
                AckStatus.QUEUED -> "$label ✓"
                null -> "Not connected to the tree"
                else -> "$label: tree rejected the command"
            }
        }
    }

    // A queued command can still be refused when the tree applies it (full,
    // or a name clash): wait for the pushed library to show it worked.
    private fun sendThenConfirm(label: String, message: ByteArray, done: (TreeLibrary) -> Boolean) {
        viewModelScope.launch {
            val status = connection.send(message)
            if (status != AckStatus.QUEUED) {
                _status.value = if (status == null) "Not connected to the tree" else "$label: tree rejected the command"
                return@launch
            }
            val ok = withTimeoutOrNull(LIBRARY_CONFIRM_MS) { connection.library.first { it != null && done(it) } } != null
            _status.value = if (ok) "$label ✓" else "$label: the tree didn't save it"
        }
    }

    // ---- the schedule ----

    val schedule: StateFlow<TreeSchedule?> get() = connection.schedule

    init {
        // The lights as the tree reports them - the timer switches them too.
        viewModelScope.launch {
            connection.scene.collect { pushed -> pushed?.scene?.lights?.let { _lightsOn.value = it } }
        }
    }

    /** Asks for the schedule (it's pushed with the library afterwards). */
    fun loadSchedule() {
        viewModelScope.launch { if (connection.schedule.value == null) connection.send(TreeProtocol.schedule()) }
    }

    fun setTimer(index: Int, t: TimerInfo) = sendThenRefresh("Timer saved", TreeProtocol.scheduleTimer(index, t))
    fun deleteTimer(index: Int) = sendThenRefresh("Timer deleted", TreeProtocol.deleteTimer(index))
    fun setEvent(index: Int, e: EventInfo) = sendThenRefresh("Saved \"${e.name}\"", TreeProtocol.scheduleEvent(index, e))
    fun deleteEvent(index: Int) = sendThenRefresh("Event deleted", TreeProtocol.deleteEvent(index))
    fun tryEvent(index: Int) = sendThenRefresh("Trying it now", TreeProtocol.runEvent(index))
    fun stopEvent() = sendThenRefresh("Event stopped", TreeProtocol.runEvent(-1))

    // ---- custom effects (the effect editor) ----

    /** The effect schema and the draft being edited, by section, as the tree sent them. */
    val fxSchema: StateFlow<Map<EffectSection, FxSectionSchema>> get() = connection.fxSchema
    val fxDraft: StateFlow<Map<EffectSection, FxSectionData>> get() = connection.fxDraft

    private fun effectsFull(): Boolean = (connection.library.value?.effects?.size ?: 0) >= TreeProtocol.MAX_EFFECTS

    /**
     * Starts editing, with the draft running in [EFFECT_SLOT]: a new effect
     * (mode -1), a copy of a built-in mode, or a saved effect (its mode
     * index) - then reads the schema (once) and the whole draft.
     */
    fun editEffect(mode: Int) {
        viewModelScope.launch {
            val label = when {
                mode < 0 -> "New effect"
                else -> "Editing ${catalog.value?.mode(mode)?.name ?: "effect"}"
            }
            if (mode != EffectModes.DRAFT || scene.value?.scene?.draft?.slot != EFFECT_SLOT) {
                val status = connection.send(TreeProtocol.fxEdit(EFFECT_SLOT, mode))
                if (status != AckStatus.QUEUED) {
                    _status.value = if (status == null) "Not connected to the tree" else "$label: tree rejected it"
                    return@launch
                }
            }
            _status.value = label
            EffectSection.entries.forEach { s ->
                if (connection.fxSchema.value[s] == null) connection.send(TreeProtocol.fxSchema(s.code))
            }
            refreshDraft()
        }
    }

    /** Leaves the editor: the draft stops (it's kept on the tree until something else is edited). */
    fun closeEffectEditor() {
        if (scene.value?.scene?.draft?.slot == EFFECT_SLOT) {
            sendThenRefresh("Effect editor closed", TreeProtocol.slotSet(EFFECT_SLOT, -1, fade = true))
        }
    }

    private suspend fun refreshDraft(sections: Collection<EffectSection> = EffectSection.entries) {
        sections.forEach { connection.send(TreeProtocol.fxGet(it.code)) }
    }

    private data class FxKey(val section: EffectSection, val item: Int, val field: Int)
    private val pendingFx = LinkedHashMap<FxKey, ParamValue>()
    private val pendingFxLock = Mutex()
    private val fxWake = Channel<Unit>(Channel.CONFLATED)

    /**
     * Changes a field of the draft - shown here at once, live on the tree a
     * moment later. Like parameters, only the newest pending value per field
     * is sent; once edits stop, the touched sections are read back.
     */
    fun setFxField(section: EffectSection, item: Int, field: Int, value: ParamValue) {
        connection.updateFxDraft(section) { d ->
            d.copy(items = d.items.map { i ->
                if (i.index != item) i else i.copy(values = i.values.mapIndexed { k, v -> if (k == field) value else v })
            })
        }
        viewModelScope.launch {
            pendingFxLock.withLock { pendingFx[FxKey(section, item, field)] = value }
            fxWake.trySend(Unit)
        }
    }

    init {
        viewModelScope.launch {
            val touched = mutableSetOf<EffectSection>()
            while (true) {
                fxWake.receive()
                while (true) {
                    val next = pendingFxLock.withLock {
                        val first = pendingFx.entries.firstOrNull() ?: return@withLock null
                        pendingFx.remove(first.key)
                        first.key to first.value
                    } ?: break
                    val (key, v) = next
                    connection.send(TreeProtocol.fxSet(key.section.code, key.item, key.field, v.number, v.color))
                    touched += key.section
                }
                // Quiet for a moment: read back what the tree made of it (ranges, linked fields).
                if (withTimeoutOrNull(FX_SETTLE_MS) { fxWake.receive() } != null) {
                    fxWake.trySend(Unit)
                } else {
                    refreshDraft(touched.toList())
                    touched.clear()
                }
            }
        }
    }

    /** Adds (actions: to rule [item]), removes or duplicates an item, then reads the draft back (numbering can shift). */
    fun fxItem(op: TreeProtocol.FxOp, section: EffectSection, item: Int) {
        viewModelScope.launch {
            when (connection.send(TreeProtocol.fxItem(op, section.code, item))) {
                AckStatus.QUEUED -> refreshDraft()
                null -> _status.value = "Not connected to the tree"
                else -> _status.value = "The tree rejected that"
            }
        }
    }

    /** Why a name can't be used to save the draft, or null if it can. */
    fun effectNameProblem(name: String): String? {
        val lib = connection.library.value ?: return "The tree's library hasn't arrived yet"
        val n = TreeProtocol.storedName(name)
        return when {
            n.isEmpty() -> "Give it a name"
            lib.effects.none { it.name == n } && effectsFull() -> "The tree holds ${TreeProtocol.MAX_EFFECTS} effects - delete one first"
            else -> null
        }
    }

    /** Stores the draft; confirmed once the tree's library lists it. */
    fun saveEffect(name: String) {
        val n = name.trim()
        viewModelScope.launch {
            val status = connection.send(TreeProtocol.fxSave(n))
            if (status != AckStatus.QUEUED) {
                _status.value = if (status == null) "Not connected to the tree" else "Saving \"$n\": tree rejected it"
                return@launch
            }
            val stored = TreeProtocol.storedName(n)
            val ok = withTimeoutOrNull(LIBRARY_CONFIRM_MS) {
                connection.library.first { lib -> lib?.effects?.any { it.name == stored } == true }
            } != null
            _status.value = if (ok) "Saved \"$stored\" ✓" else "Saving \"$n\": the tree didn't save it (too big?)"
            refreshDraft(listOf(EffectSection.SETTINGS))   // its new name
        }
    }

    fun deleteEffect(effect: EffectInfo) = sendThenRefresh("Deleted \"${effect.name}\"", TreeProtocol.deleteEffect(effect.position))

    /** Plays a saved effect in [EFFECT_SLOT]. */
    fun playEffect(effect: EffectInfo) =
        sendThenRefresh("Playing \"${effect.name}\"", TreeProtocol.slotSet(EFFECT_SLOT, effect.mode, fade = true))

    // ---- renderer page ----

    /**
     * The tree's LED positions. Kept on the phone ([positionsFile]) with their
     * fingerprint ([keptPositionsCrc]), and fetched again only when the tree's
     * fingerprint - in its HELLO, and pushed when they change - differs: after
     * a reflash with a new map, say, not on every connect. Null until the kept
     * copy or the tree has them; a failure if the tree couldn't send them and
     * there's no kept copy.
     */
    private val _ledLayout = MutableStateFlow<Result<LedLayout>?>(null)
    val ledLayout: StateFlow<Result<LedLayout>?> = _ledLayout.asStateFlow()

    /**
     * The renderer page's engine output. All dark for now, which is exactly
     * what the engine renders until it has scene content; to be replaced by
     * frames streamed from the tree. The page only reads the interface.
     */
    val rendererFrames: LedFrameSource = DarkFrameSource(TreeProtocol.STRING_LENGTHS.sum())

    private val positionsFile = File(app.filesDir, LedLayout.CSV_NAME)
    /** The fingerprint of the kept positions; null if there are none (or the tree sent none). */
    @Volatile private var keptPositionsCrc: Long? =
        prefs.getLong(KEY_POSITIONS_CRC, -1L).takeIf { it >= 0 && positionsFile.isFile }
    private val positionsLock = Mutex()

    init {
        // The kept copy, until (and unless) the tree has different ones.
        viewModelScope.launch(Dispatchers.IO) {
            if (positionsFile.isFile) {
                runCatching { LedLayout.parseCsv(positionsFile.readText()) }
                    .onSuccess { kept -> _ledLayout.compareAndSet(null, Result.success(kept)) }
                    .onFailure { keptPositionsCrc = null }
            }
        }
        // On connect, and whenever the tree says its positions changed.
        viewModelScope.launch {
            combine(connection.state, connection.positionsCrc) { s, crc -> (s is TreeConnection.State.Connected) to crc }
                .collect { (connected, _) -> if (connected) refreshPositions() }
        }
    }

    private suspend fun refreshPositions() = positionsLock.withLock {
        // Again if the tree's positions moved on while these were fetched.
        repeat(3) {
            if (connection.state.value !is TreeConnection.State.Connected) return@withLock
            val treeCrc = connection.positionsCrc.value
            val haveCopy = _ledLayout.value?.isSuccess == true
            if (treeCrc != null && haveCopy && treeCrc == keptPositionsCrc) return@withLock   // up to date
            val result = connection.fetchPositions() ?: return@withLock   // disconnected: next connect
            val got = result.getOrNull()
            if (got == null) {
                // Keep a copy we already have; otherwise say why there's nothing to show.
                if (!haveCopy) _ledLayout.value = result.map { it.layout }
                return@withLock
            }
            _ledLayout.value = Result.success(got.layout)
            keptPositionsCrc = got.crc
            withContext(Dispatchers.IO) {
                runCatching {
                    val host = (connection.state.value as? TreeConnection.State.Connected)?.host ?: "the tree"
                    val tmp = File(positionsFile.path + ".tmp")
                    tmp.writeText(got.layout.toCsv("LED positions from $host, fingerprint %08x, %s (the app's copy).".format(
                        got.crc, java.time.Instant.now())))
                    tmp.renameTo(positionsFile)
                    prefs.edit().putLong(KEY_POSITIONS_CRC, got.crc).apply()
                }
            }
            if (treeCrc == null) return@withLock   // a tree without fingerprints: once per connect
        }
    }

    // ---- helpers ----

    private fun sendNow(label: String, message: ByteArray) {
        viewModelScope.launch {
            _status.value = when (connection.send(message)) {
                AckStatus.QUEUED -> "$label ✓"
                null -> "Not connected to the tree"
                else -> "$label: tree rejected the command"
            }
        }
    }

    private fun loadColor(key: String, default: PickerColor) = PickerColor(
        prefs.getFloat("${key}_hue", default.hue),
        prefs.getFloat("${key}_sat", default.saturation),
        prefs.getFloat("${key}_bright", default.brightness),
    )

    private fun saveColor(key: String, c: PickerColor) {
        prefs.edit()
            .putFloat("${key}_hue", c.hue)
            .putFloat("${key}_sat", c.saturation)
            .putFloat("${key}_bright", c.brightness)
            .apply()
    }

    override fun onCleared() {
        play.close()
        connection.close()
    }

    private companion object {
        const val DISCOVERY_TIMEOUT_MS = 4000L
        const val STATUS_POLL_MS = 1000L
        const val PARAM_EDIT_HOLD_MS = 2500L
        const val LIBRARY_CONFIRM_MS = 3000L
        const val FX_SETTLE_MS = 600L
        /** Where effects play and are edited: slot 2, over the Colors canvas. */
        const val EFFECT_SLOT = 1
        // Radius is a uint16 on the wire; putShort keeps the bit pattern, so
        // 0xFFFF arrives as 65535 = "any radius".
        const val UNLIMITED_RADIUS_MM = 0xFFFF
        /** The kept positions' fingerprint (prefs), saved with [LedLayout.CSV_NAME]. */
        const val KEY_POSITIONS_CRC = "positions_crc"
    }
}
