package com.neotree.app.render

import com.neotree.app.net.TreeConnection
import com.neotree.app.net.TreeProtocol
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.emitAll
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.withContext
import kotlin.math.pow
import kotlin.math.roundToInt

/**
 * One frame of engine output for the Renderer page: 0xRRGGBB per LED (the
 * top byte is ignored) exactly as sent to the LEDs - after brightness and
 * gamma, so linear light ([DisplayGamma] turns it into screen color). Array
 * index = LED number. LEDs past the end of [rgb] are dark, so an empty frame
 * is an all-dark tree. [lightsOn] false: the tree's lights are switched off
 * (schedule or app), which is why it's dark.
 *
 * Don't change [rgb] after the frame is emitted - the page may be drawing
 * it. Emit a new LedFrame (a new object, so the StateFlow sees a change) for
 * every frame; recycling a few arrays in rotation is fine.
 */
class LedFrame(val rgb: IntArray, val lightsOn: Boolean = true) {
    companion object {
        fun dark(ledCount: Int) = LedFrame(IntArray(ledCount))

        /**
         * Parses the tree's FRAME push (with its 0x8B type byte):
         * [u32 frame number][u8 flags: bit 0 lights on][u16 count] then
         * count x [r][g][b]. Null if it's malformed.
         */
        fun parseTreeFrame(frame: ByteArray): LedFrame? {
            if (frame.size < HEADER) return null
            val count = (frame[6].toInt() and 0xFF) or ((frame[7].toInt() and 0xFF) shl 8)
            if (count > LedLayout.MAX_LEDS || frame.size < HEADER + 3 * count) return null
            val rgb = IntArray(count) { i ->
                val at = HEADER + 3 * i
                ((frame[at].toInt() and 0xFF) shl 16) or ((frame[at + 1].toInt() and 0xFF) shl 8) or
                    (frame[at + 2].toInt() and 0xFF)
            }
            return LedFrame(rgb, lightsOn = (frame[5].toInt() and 1) != 0)
        }

        private const val HEADER = 8   // type byte + frame number + flags + count
    }
}

/**
 * Where the Renderer page's "engine output" colors come from. The page only
 * reads [frames], and only collects it while it's on screen - so a source
 * that streams from the tree, built with
 * `stateIn(scope, SharingStarted.WhileSubscribed(...), null)`, streams only
 * while someone is looking at the page.
 */
interface LedFrameSource {
    /** Short description for the page's overlay, e.g. "live from the tree". */
    val label: String

    /** The newest frame; null when there's none (not streaming yet) - drawn as all dark. */
    val frames: StateFlow<LedFrame?>
}

/** Every LED dark: for previews and tests. */
class DarkFrameSource(ledCount: Int) : LedFrameSource {
    override val label = "all dark"
    override val frames: StateFlow<LedFrame?> = MutableStateFlow(LedFrame.dark(ledCount)).asStateFlow()
}

/**
 * The tree's actual LED colors, streamed (FRAMES) while the Renderer page is
 * collecting and the tree is connected: asks for [fps] when it starts (and
 * after every reconnect), stops the stream when the page goes away. The tree
 * streams to one connection at a time; this one takes it over.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class TreeFrameSource(
    private val connection: TreeConnection,
    scope: CoroutineScope,
    private val fps: Int = TreeProtocol.FRAMES_FPS,
) : LedFrameSource {
    override val label = "live from the tree, up to $fps a second"

    override val frames: StateFlow<LedFrame?> = connection.state
        .map { it is TreeConnection.State.Connected }
        .distinctUntilChanged()
        .flatMapLatest { connected ->
            if (!connected) {
                flowOf<LedFrame?>(null)
            } else {
                flow<LedFrame?> {
                    connection.clearFrame()
                    connection.send(TreeProtocol.frames(fps))
                    try {
                        emitAll(connection.frame)
                    } finally {
                        withContext(NonCancellable) {
                            if (connection.state.value is TreeConnection.State.Connected) {
                                connection.send(TreeProtocol.frames(0))
                            }
                        }
                    }
                }
            }
        }
        // A rotation or a quick trip to another page doesn't restart the stream.
        .stateIn(scope, SharingStarted.WhileSubscribed(STOP_AFTER_MS), null)

    private companion object {
        const val STOP_AFTER_MS = 2000L
    }
}

/**
 * The LEDs' bytes are linear light (the engine applied gamma for them); a
 * screen expects sRGB. Shown raw, dim LEDs look far too dark on the phone.
 */
object DisplayGamma {
    private val table = IntArray(256) { v ->
        val l = v / 255.0
        val s = if (l <= 0.0031308) 12.92 * l else 1.055 * l.pow(1 / 2.4) - 0.055
        (s * 255).roundToInt().coerceIn(0, 255)
    }

    /** 0xRRGGBB of linear-light bytes -> opaque 0xAARRGGBB in screen color. */
    fun toScreenArgb(rgb: Int): Int =
        (0xFF shl 24) or (table[(rgb shr 16) and 0xFF] shl 16) or (table[(rgb shr 8) and 0xFF] shl 8) or table[rgb and 0xFF]
}
