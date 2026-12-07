package com.neotree.app.render

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class LedLayoutTest {
    private val sample = """
        # a comment
        # another
        index,z_mm,radius_mm,angle_deg,source
        0,100.0,200.0,0.0,mapped
        1,500.0,100.0,90.0,synthetic
        3,1100.0,50.0,180.0,mapped
    """.trimIndent()

    @Test
    fun parsesAndConvertsLikeTheEngine() {
        val layout = LedLayout.parseCsv(sample)
        assertEquals(4, layout.count)   // highest index + 1
        assertEquals(200f, layout.xMm[0], 1e-3f)
        assertEquals(0f, layout.yMm[0], 1e-3f)
        assertEquals(100f, layout.zMm[0], 1e-3f)
        assertEquals(0f, layout.xMm[1], 1e-3f)   // 90 degrees: +y
        assertEquals(100f, layout.yMm[1], 1e-3f)
        assertEquals(-50f, layout.xMm[3], 1e-3f)  // 180 degrees: -x
        assertEquals(PositionSource.MAPPED, layout.source[0])
        assertEquals(PositionSource.SYNTHETIC, layout.source[1])
        assertEquals(PositionSource.NONE, layout.source[2])   // not in the file
        assertEquals(2, layout.mappedCount)
        assertEquals(1, layout.syntheticCount)
        assertEquals(listOf(0, 1, 3), layout.positioned.toList())
    }

    @Test
    fun heightRangeIgnoresUnpositionedLeds() {
        val layout = LedLayout.parseCsv(sample)
        assertEquals(100f, layout.minZMm, 0f)
        assertEquals(1100f, layout.maxZMm, 0f)
        assertEquals(0f, layout.height01(0), 1e-6f)
        assertEquals(0.4f, layout.height01(1), 1e-6f)
        assertEquals(1f, layout.height01(3), 1e-6f)
    }

    @Test
    fun acceptsWindowsLineEndings() {
        val layout = LedLayout.parseCsv(sample.replace("\n", "\r\n"))
        assertEquals(PositionSource.MAPPED, layout.source[3])
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsIndexOutOfRange() {
        LedLayout.parseCsv("index,z_mm,radius_mm,angle_deg,source\n1000,0,0,0,mapped")
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsUnknownSource() {
        LedLayout.parseCsv("index,z_mm,radius_mm,angle_deg,source\n0,0,0,0,guessed")
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsBadNumber() {
        LedLayout.parseCsv("index,z_mm,radius_mm,angle_deg,source\n0,tall,0,0,mapped")
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsEmptyFile() {
        LedLayout.parseCsv("# nothing here\nindex,z_mm,radius_mm,angle_deg,source\n")
    }

    /** The simulator's positions file (the format the phone keeps its copy in) parses, and agrees with its header comment. */
    @Test
    fun simPositionsFileParses() {
        // Unit tests run from the app module's directory.
        val file = File("../../sim/data/${LedLayout.CSV_NAME}")
        assertTrue("missing ${file.absolutePath}", file.isFile)
        val text = file.readText()
        val layout = LedLayout.parseCsv(text)
        assertEquals(LedLayout.MAX_LEDS, layout.count)
        assertEquals(layout.positioned.size, layout.mappedCount + layout.syntheticCount)
        Regex("""# (\d+) mapped, (\d+) synthetic""").find(text)?.let {
            assertEquals(it.groupValues[1].toInt(), layout.mappedCount)
            assertEquals(it.groupValues[2].toInt(), layout.syntheticCount)
        }
    }

    @Test
    fun csvRoundTripKeepsEveryLed() {
        val layout = LedLayout.parseCsv(sample)
        val again = LedLayout.parseCsv(layout.toCsv("kept copy\nsecond line"))
        assertEquals(layout.count, again.count)
        for (i in 0 until layout.count) {
            assertEquals(layout.source[i], again.source[i])
            assertEquals(layout.xMm[i], again.xMm[i], 1e-2f)
            assertEquals(layout.yMm[i], again.yMm[i], 1e-2f)
            assertEquals(layout.zMm[i], again.zMm[i], 1e-2f)
        }
    }

    /** [0x89][crc][total][first][n] then n x (x, y, z, source), little-endian. */
    private fun page(total: Int, first: Int, leds: List<IntArray>, crc: Int = 0xCAFEF00D.toInt()): ByteArray {
        val b = java.nio.ByteBuffer.allocate(11 + 7 * leds.size).order(java.nio.ByteOrder.LITTLE_ENDIAN)
        b.put(0x89.toByte()).putInt(crc).putShort(total.toShort()).putShort(first.toShort()).putShort(leds.size.toShort())
        for (l in leds) b.putShort(l[0].toShort()).putShort(l[1].toShort()).putShort(l[2].toShort()).put(l[3].toByte())
        return b.array()
    }

    @Test
    fun assemblesPositionsPages() {
        val p = PositionsAssembler()
        assertTrue(p.add(page(3, 0, listOf(intArrayOf(-200, 0, 100, 1), intArrayOf(0, 0, 0, 0)))))
        assertEquals(2, p.next)
        assertTrue(!p.complete)
        assertTrue(!p.add(page(3, 0, listOf(intArrayOf(1, 1, 1, 1)))))   // not the page asked for
        assertTrue(p.add(page(3, 2, listOf(intArrayOf(5, -7, 1900, 2)))))
        assertTrue(p.complete)
        val layout = p.build()
        assertEquals(3, layout.count)
        assertEquals(-200f, layout.xMm[0], 0f)
        assertEquals(100f, layout.zMm[0], 0f)
        assertEquals(PositionSource.MAPPED, layout.source[0])
        assertEquals(PositionSource.NONE, layout.source[1])
        assertEquals(PositionSource.SYNTHETIC, layout.source[2])
        assertEquals(-7f, layout.yMm[2], 0f)
        assertEquals(listOf(0, 2), layout.positioned.toList())
        assertEquals(0xCAFEF00DL, p.crc)   // unsigned
        assertTrue(!p.changed)
    }

    @Test
    fun noticesPositionsChangingMidFetch() {
        val p = PositionsAssembler()
        assertTrue(p.add(page(2, 0, listOf(intArrayOf(1, 2, 3, 1)), crc = 1)))
        assertTrue(!p.add(page(2, 1, listOf(intArrayOf(4, 5, 6, 1)), crc = 2)))
        assertTrue(p.changed)
        assertTrue(!p.complete)
    }

    @Test
    fun rejectsATruncatedPage() {
        val full = page(2, 0, listOf(intArrayOf(1, 2, 3, 1), intArrayOf(4, 5, 6, 1)))
        assertTrue(!PositionsAssembler().add(full.copyOf(full.size - 3)))
    }
}
