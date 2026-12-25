package de.mitauri.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HearingTest {
    private val room = List(400) { 60.0 + it % 7 }
    private val word = listOf(700.0, 1900.0, 3000.0, 2100.0, 500.0, 1000.0, 1500.0, 2900.0, 2700.0, 1200.0, 2000.0, 2600.0)

    /** What was decided, by the number of frames heard until then. Stops where the recording would. */
    private fun decisions(levels: List<Double>): List<Pair<Int, Hearing.Step>> {
        val hearing = Hearing()
        val found = mutableListOf<Pair<Int, Hearing.Step>>()
        for ((index, level) in levels.withIndex()) {
            val step = hearing.hear(level)
            if (step != Hearing.Step.GO_ON) found += index + 1 to step
            if (step == Hearing.Step.FINISHED || step == Hearing.Step.NOTHING_SAID) break
        }
        return found
    }

    @Test
    fun waitsTheSameAfterAWordAsItAlwaysDid() {
        val end = 20 + word.size
        val expected = listOf(end + Hearing.PREPARE_SILENCE_FRAMES to Hearing.Step.PAUSED, end + Hearing.END_SILENCE_FRAMES to Hearing.Step.FINISHED)
        assertEquals(expected, decisions(room.take(20) + word + room))
    }

    /** The first 0.3 s set how loud the room is, so talking in them used to make everything after count as silence. */
    @Test
    fun hearsSomeoneWhoSpeaksRightAway() {
        for (lead in 0..9) {
            val end = lead + word.size
            val last = decisions(room.take(lead) + word + room).last()
            assertEquals("after $lead quiet frames", end + Hearing.END_SILENCE_FRAMES to Hearing.Step.FINISHED, last)
        }
    }

    @Test
    fun speakingOnTakesThePauseBack() {
        val steps = decisions(room.take(20) + word + room.take(12) + word + room).map { it.second }
        assertEquals(listOf(Hearing.Step.PAUSED, Hearing.Step.SPOKE_ON, Hearing.Step.PAUSED, Hearing.Step.FINISHED), steps)
    }

    @Test
    fun aRoomWithoutSpeechEndsAfterSixSeconds() {
        assertEquals(listOf(200 to Hearing.Step.NOTHING_SAID), decisions(room))
        assertEquals(listOf(200 to Hearing.Step.NOTHING_SAID), decisions(List(400) { 900.0 }))
    }

    @Test
    fun aClickIsNotSpeech() {
        val hearing = Hearing()
        (room.take(20) + listOf(4000.0, 4000.0) + room.take(50)).forEach(hearing::hear)
        assertFalse(hearing.speaking)
        word.forEach(hearing::hear)
        assertTrue(hearing.speaking)
    }
}
