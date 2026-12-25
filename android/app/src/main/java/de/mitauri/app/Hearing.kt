package de.mitauri.app

/**
 * Decides from how loud each 30 ms of a recording is whether someone speaks, pauses or has finished. Pure, so it's
 * tested without a phone.
 */
class Hearing {
    enum class Step { GO_ON, PAUSED, SPOKE_ON, FINISHED, NOTHING_SAID }

    private val levels = ArrayList<Double>()
    private var noise = 0.0
    private var loudStreak = 0
    private var silence = 0
    private var paused = false

    var speaking = false
        private set

    fun hear(level: Double): Step {
        levels += level
        if (levels.size <= NOISE_FRAMES) {
            noise = maxOf(noise, level)
            return Step.GO_ON
        }
        judge(level)
        // Speech right from the start was taken for noise, which only a clearly quieter moment shows. So what was
        // heard until then is judged again. Once speech was found, nothing about the noise changes any more.
        val quiet = (levels.size - NOISE_FRAMES until levels.size).maxOf { levels[it] }
        if (!speaking && quiet * SPEECH_OVER_NOISE < noise) {
            noise = quiet
            loudStreak = 0
            silence = 0
            levels.forEach(::judge)
        }
        if (paused && silence == 0) {
            paused = false
            return Step.SPOKE_ON
        }
        return when {
            speaking && silence >= END_SILENCE_FRAMES -> Step.FINISHED
            speaking && silence >= PREPARE_SILENCE_FRAMES && !paused -> {
                paused = true
                Step.PAUSED
            }
            !speaking && levels.size >= NO_SPEECH_FRAMES -> Step.NOTHING_SAID
            else -> Step.GO_ON
        }
    }

    private fun judge(level: Double) {
        val loud = level > maxOf(noise * SPEECH_OVER_NOISE, MIN_THRESHOLD)
        loudStreak = if (loud) loudStreak + 1 else 0
        if (loudStreak >= SPEECH_START_FRAMES) speaking = true
        silence = if (loud) 0 else silence + 1
    }

    companion object {
        const val END_SILENCE_FRAMES = 20 // 0.6 s
        const val PREPARE_SILENCE_FRAMES = 8 // 0.24 s: the rest of the wait hides the time hearing takes
        private const val NO_SPEECH_FRAMES = 200 // 6 s
        private const val SPEECH_START_FRAMES = 3
        private const val NOISE_FRAMES = 10
        private const val MIN_THRESHOLD = 300.0
        private const val SPEECH_OVER_NOISE = 2.5
    }
}
