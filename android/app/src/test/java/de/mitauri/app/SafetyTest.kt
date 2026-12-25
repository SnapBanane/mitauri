package de.mitauri.app

import java.io.File
import java.io.IOException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class SafetyTest {
    /** The page can say it's loaded again before the first touch was answered. */
    @Test
    fun theDoorButtonIsNeverPressedTwice() {
        val steps = DoorSteps(2)
        assertEquals(DoorSteps.Next.TOUCH, steps.next())
        assertEquals(DoorSteps.Next.WAIT, steps.next())
        steps.answered("open")
        assertEquals(DoorSteps.Next.WAIT, steps.next())
    }

    @Test
    fun theDoorLoginIsTriedTwiceAtMost() {
        val steps = DoorSteps(2)
        repeat(2) {
            assertEquals(DoorSteps.Next.TOUCH, steps.next())
            assertEquals(DoorSteps.Next.WAIT, steps.next()) // The same page again doesn't use up a try.
            steps.answered("login")
        }
        assertEquals(DoorSteps.Next.GIVE_UP, steps.next())
    }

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
