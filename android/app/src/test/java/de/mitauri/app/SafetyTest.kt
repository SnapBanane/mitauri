package de.mitauri.app

import java.io.File
import java.io.IOException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class SafetyTest {
    @Test
    fun aFailedSaveKeepsTheOldContent() {
        val folder = File.createTempFile("mitauri", "").apply { delete(); mkdirs() }
        try {
            val file = File(folder, "chat.enc")
            replaceFile(file, "old".toByteArray())
            replaceFile(file, "newer".toByteArray())
            assertEquals("newer", file.readText())
            assertEquals(listOf("chat.enc"), folder.list()!!.toList())
            File(folder, "chat.enc.new").mkdirs() // Writing can't work now.
            assertThrows(IOException::class.java) { replaceFile(file, "lost".toByteArray()) }
            assertEquals("newer", file.readText())
        } finally {
            folder.deleteRecursively()
        }
    }
}
