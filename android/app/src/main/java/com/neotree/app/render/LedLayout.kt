package com.neotree.app.render

import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/** Where an LED's position came from - the same three cases as the engine's PositionSource. */
enum class PositionSource { MAPPED, SYNTHETIC, NONE }

/**
 * The tree's LED positions, in the engine's space: z up, millimeters, the
 * trunk on the z axis. Fetched from the tree (POSITIONS, [PositionsAssembler])
 * when its positions fingerprint differs from the kept copy's, and kept on the
 * phone as a tree_positions.csv-format file; the renderer only reads it. Array index =
 * LED number.
 */
class LedLayout(
    val xMm: FloatArray,
    val yMm: FloatArray,
    val zMm: FloatArray,
    val source: Array<PositionSource>,
) {
    val count: Int get() = source.size

    /** Indices of LEDs that have a position, in index order - the ones to draw. */
    val positioned: IntArray = source.indices.filter { source[it] != PositionSource.NONE }.toIntArray()
    val mappedCount: Int = source.count { it == PositionSource.MAPPED }
    val syntheticCount: Int = source.count { it == PositionSource.SYNTHETIC }

    /** Height range of the positioned LEDs (0 if there are none). */
    val minZMm: Float = positioned.minOfOrNull { zMm[it] } ?: 0f
    val maxZMm: Float = positioned.maxOfOrNull { zMm[it] } ?: 0f

    /** 0 = lowest positioned LED, 1 = highest (engine LedGeometry::height01). */
    fun height01(i: Int): Float {
        val span = maxZMm - minZMm
        return if (span > 0f) (zMm[i] - minZMm) / span else 0f
    }

    /** In tree_positions.csv's format (every LED, unpositioned ones as "none"); [parseCsv] reads it back. */
    fun toCsv(comment: String): String = buildString {
        comment.lines().forEach { append("# ").append(it).append('\n') }
        append("index,z_mm,radius_mm,angle_deg,source\n")
        for (i in 0 until count) {
            val r = sqrt(xMm[i] * xMm[i] + yMm[i] * yMm[i])
            var a = Math.toDegrees(atan2(yMm[i], xMm[i]).toDouble())
            if (a < 0) a += 360.0
            val s = when (source[i]) {
                PositionSource.MAPPED -> "mapped"
                PositionSource.SYNTHETIC -> "synthetic"
                PositionSource.NONE -> "none"
            }
            append("$i,${zMm[i]},$r,$a,$s\n")
        }
    }

    companion object {
        /** The engine's LedGeometry::max_leds. */
        const val MAX_LEDS = 1000
        /** The simulator's positions file (sim/data), whose format the phone's copy uses too. */
        const val CSV_NAME = "tree_positions.csv"

        /**
         * Parses tree_positions.csv (mapping/generate_sim_positions.py): '#'
         * comment lines, a header `index,z_mm,radius_mm,angle_deg,source`, then
         * one LED per line with angle in degrees CCW from +x. Converted to
         * cartesian as the engine does (led_point_from_cylindrical). LEDs
         * missing from the file get no position. Same rules and errors as
         * sim/common/positions_csv.cpp; throws IllegalArgumentException.
         */
        fun parseCsv(text: String): LedLayout {
            data class Row(val index: Int, val x: Float, val y: Float, val z: Float, val source: PositionSource)

            val rows = ArrayList<Row>(MAX_LEDS)
            var headerSeen = false
            text.lineSequence().forEachIndexed { n, raw ->
                val line = raw.trimEnd('\r')
                if (line.isEmpty() || line[0] == '#') return@forEachIndexed
                if (!headerSeen) {
                    headerSeen = true   // index,z_mm,radius_mm,angle_deg,source
                    return@forEachIndexed
                }
                val f = line.split(',')
                val lineNo = n + 1
                val index = f[0].trim().toIntOrNull()
                require(index != null && index in 0 until MAX_LEDS) { "line $lineNo: bad LED index '${f[0]}'" }
                require(f.size >= 5) { "line $lineNo: expected 5 fields, got ${f.size}" }
                val source = when (f[4].trim()) {
                    "mapped" -> PositionSource.MAPPED
                    "synthetic" -> PositionSource.SYNTHETIC
                    "none" -> PositionSource.NONE
                    else -> throw IllegalArgumentException("line $lineNo: unknown source '${f[4]}'")
                }
                fun number(field: Int, name: String) =
                    f[field].trim().toFloatOrNull() ?: throw IllegalArgumentException("line $lineNo: bad $name '${f[field]}'")
                val z = number(1, "z_mm")
                val r = number(2, "radius_mm")
                val a = Math.toRadians(number(3, "angle_deg").toDouble())
                rows += Row(index, (r * cos(a)).toFloat(), (r * sin(a)).toFloat(), z, source)
            }
            require(rows.isNotEmpty()) { "no LEDs" }

            val count = rows.maxOf { it.index } + 1
            val x = FloatArray(count)
            val y = FloatArray(count)
            val z = FloatArray(count)
            val source = Array(count) { PositionSource.NONE }
            for (row in rows) {
                x[row.index] = row.x
                y[row.index] = row.y
                z[row.index] = row.z
                source[row.index] = row.source
            }
            return LedLayout(x, y, z, source)
        }
    }
}

/**
 * Builds a [LedLayout] from the tree's POSITIONS reply pages
 * (firmware/include/neo_tree_net_server.hpp): each is
 * [0x89][u32 fingerprint][u16 total][u16 first][u16 count] then
 * count x [i16 x][i16 y][i16 z][u8 source], little-endian, mm. Ask for
 * [next] until [complete]. Every page must carry the same fingerprint (a
 * different one means the positions changed part-way: start again).
 */
class PositionsAssembler {
    var total = -1
        private set
    /** The first LED still missing - what to ask for next. */
    var next = 0
        private set
    /** The positions' fingerprint (CRC-32, as in the tree's HELLO), from the first page; -1 before. */
    var crc = -1L
        private set
    /** A page came with a different fingerprint: the positions changed while being fetched. */
    var changed = false
        private set
    val complete: Boolean get() = total >= 0 && next >= total

    private var x = FloatArray(0)
    private var y = FloatArray(0)
    private var z = FloatArray(0)
    private var source = emptyArray<PositionSource>()

    /** Adds one page (with its 0x89 type byte); false if it's malformed, not the page for [next], or [changed]. */
    fun add(frame: ByteArray): Boolean {
        if (frame.size < HEADER) return false
        fun u16(at: Int) = (frame[at].toInt() and 0xFF) or ((frame[at + 1].toInt() and 0xFF) shl 8)
        fun i16(at: Int) = u16(at).toShort().toFloat()
        val pageCrc = u16(1).toLong() or (u16(3).toLong() shl 16)
        val pageTotal = u16(5)
        val first = u16(7)
        val n = u16(9)
        if (pageTotal > LedLayout.MAX_LEDS || first != next || frame.size < HEADER + 7 * n) return false
        if (total < 0) {
            total = pageTotal
            crc = pageCrc
            x = FloatArray(total)
            y = FloatArray(total)
            z = FloatArray(total)
            source = Array(total) { PositionSource.NONE }
        } else if (pageTotal != total || pageCrc != crc) {
            changed = true
            return false
        }
        if (n == 0 && next < total || first + n > total) return false
        for (k in 0 until n) {
            val at = HEADER + 7 * k
            val i = first + k
            x[i] = i16(at)
            y[i] = i16(at + 2)
            z[i] = i16(at + 4)
            source[i] = when (frame[at + 6].toInt()) {
                1 -> PositionSource.MAPPED
                2 -> PositionSource.SYNTHETIC
                else -> PositionSource.NONE
            }
        }
        next = first + n
        return true
    }

    fun build(): LedLayout {
        check(complete) { "positions incomplete: $next of $total" }
        return LedLayout(x, y, z, source)
    }

    private companion object {
        const val HEADER = 11   // type byte + fingerprint + total + first + count
    }
}
