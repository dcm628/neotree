package com.neotree.app.render

import com.neotree.app.net.TreeProtocol
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class LedFramesTest {
    /** [0x8B][u32 number][flags][u16 count] then count x r g b. */
    private fun treeFrame(number: Int, lightsOn: Boolean, rgb: List<IntArray>): ByteArray {
        val b = java.nio.ByteBuffer.allocate(8 + 3 * rgb.size).order(java.nio.ByteOrder.LITTLE_ENDIAN)
        b.put(TreeProtocol.REPLY_FRAME.toByte()).putInt(number).put(if (lightsOn) 1 else 0).putShort(rgb.size.toShort())
        for (c in rgb) b.put(c[0].toByte()).put(c[1].toByte()).put(c[2].toByte())
        return b.array()
    }

    @Test
    fun parsesATreeFrame() {
        val f = LedFrame.parseTreeFrame(treeFrame(7, true, listOf(intArrayOf(255, 0, 16), intArrayOf(1, 2, 3))))!!
        assertEquals(2, f.rgb.size)
        assertEquals(0xFF0010, f.rgb[0])
        assertEquals(0x010203, f.rgb[1])
        assertTrue(f.lightsOn)
        assertTrue(!LedFrame.parseTreeFrame(treeFrame(8, false, emptyList()))!!.lightsOn)
    }

    @Test
    fun rejectsATruncatedFrame() {
        val full = treeFrame(1, true, listOf(intArrayOf(1, 2, 3), intArrayOf(4, 5, 6)))
        assertNull(LedFrame.parseTreeFrame(full.copyOf(full.size - 1)))
        assertNull(LedFrame.parseTreeFrame(full.copyOf(5)))
    }

    @Test
    fun screenGammaBrightensDimLightAndKeepsTheEnds() {
        assertEquals(0xFF000000.toInt(), DisplayGamma.toScreenArgb(0))
        assertEquals(0xFFFFFFFF.toInt(), DisplayGamma.toScreenArgb(0xFFFFFF))
        // Linear 50% light is sRGB ~188, not 128.
        assertEquals(188, (DisplayGamma.toScreenArgb(0x808080) shr 16) and 0xFF)
        // Channels stay separate.
        assertEquals(0xFF000000.toInt() or (188 shl 8), DisplayGamma.toScreenArgb(0x008000))
    }

    @Test
    fun framesCommandClampsTheRate() {
        assertArrayEquals(byteArrayOf(55, 20), TreeProtocol.frames(20))
        assertArrayEquals(byteArrayOf(55, 30), TreeProtocol.frames(90))
        assertArrayEquals(byteArrayOf(55, 0), TreeProtocol.frames(0))
    }
}
