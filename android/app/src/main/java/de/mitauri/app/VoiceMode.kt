package de.mitauri.app

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.media.ToneGenerator
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.concurrent.CompletableFuture
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import kotlin.math.sqrt
import okhttp3.Call
import org.json.JSONObject

/** One spoken exchange. The microphone and player exist only during it, then are released. */
object VoiceMode {
    private const val SAMPLE_RATE = 16_000
    private const val FRAME_SAMPLES = 480 // 30 ms
    private const val HEARD_YOU_VOLUME = 40 // percent of the media volume
    private const val HEARD_YOU_MILLIS = 70
    private const val MAX_FRAMES = 1000 // 30 s
    private const val MESSAGE_HOLD_MILLIS = 3_000L

    private val SENTENCE_END = Regex("""(?<=[.!?])\s+""")
    private val main = Handler(Looper.getMainLooper())
    private val hide = Runnable { Island.hide() }
    // Not a single thread: an answer nobody listens to any more still lands in the chat, and mustn't hold up the next question.
    private val background = Executors.newCachedThreadPool()

    @Volatile
    private var session = 0 // Work from an earlier session checks this and stops.
    private var player: MediaPlayer? = null
    private var upNext: MediaPlayer? = null // Already opened, so it starts without a gap.
    private var appContext: Context? = null
    private var focus: AudioFocusRequest? = null

    /** Set during a call: runs after each exchange, with false when nobody spoke or it failed. */
    var afterExchange: ((Boolean) -> Unit)? = null

    @Volatile
    var isListening = false
        private set

    /** From listening until the answer was spoken. */
    @Volatile
    var isBusy = false
        private set(value) {
            field = value
            keepAwake(value)
        }

    private var silence: AudioTrack? = null

    /**
     * Plays silence. Bluetooth headphones sleep between sounds and need a moment to wake, longer still when they're
     * also connected to a computer, and the start of the answer got lost in it.
     */
    private fun keepAwake(on: Boolean) {
        if (on == (silence != null)) return
        silence?.release()
        silence = null
        if (!on) return
        val track = try {
            AudioTrack.Builder()
                .setAudioAttributes(speechAttributes)
                .setAudioFormat(
                    AudioFormat.Builder().setSampleRate(SAMPLE_RATE).setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build(),
                )
                .setBufferSizeInBytes(SAMPLE_RATE * 2) // a second
                .setTransferMode(AudioTrack.MODE_STATIC)
                .build()
        } catch (_: RuntimeException) {
            return // Without it the answer still plays.
        }
        silence = track
        try {
            track.write(ShortArray(SAMPLE_RATE), 0, SAMPLE_RATE)
            track.setLoopPoints(0, SAMPLE_RATE, -1)
            track.play()
        } catch (_: IllegalStateException) {
            keepAwake(false)
        }
    }

    /** Must be called from a visible screen, because Android only lends the microphone to those. */
    fun listen(context: Context, onFinished: () -> Unit = {}) {
        val app = context.applicationContext
        appContext = app
        Mitauri.init(app)
        stop()
        val current = session
        val conversation = afterExchange
        isListening = true
        isBusy = true
        // The microphone comes first, so what's said right away doesn't wait for the pill or a new connection.
        Thread {
            val asked = try {
                record(app, current, conversation)
            } catch (_: RuntimeException) {
                main.post { if (current == session) fail("Microphone unavailable") }
                false
            }
            main.post {
                onFinished()
                if (current == session) {
                    isListening = false
                    if (!asked && !failing) {
                        isBusy = false
                        Island.hide()
                        afterExchange?.invoke(false)
                    }
                }
            }
        }.start()
        Mitauri.connectIfNeeded()
        Island.show(app, IslandMode.LISTENING, "Listening")
    }

    /** Says something, then runs the next step, even if it couldn't be spoken. */
    fun speakThen(context: Context, text: String, then: () -> Unit) {
        val app = context.applicationContext
        appContext = app
        Mitauri.init(app)
        stop()
        isBusy = true
        Island.show(app, IslandMode.THINKING, "Thinking")
        val playback = Playback(app, session, then)
        text.split(SENTENCE_END).filter { it.isNotBlank() }.forEach { playback.add(it, "en") }
        playback.finishAdding()
    }

    fun fail(message: String) {
        failing = true
        isBusy = false
        releasePlayer() // Otherwise music would stay quiet until the next question.
        Island.update(IslandMode.MESSAGE, message)
        main.removeCallbacks(hide)
        main.postDelayed(hide, MESSAGE_HOLD_MILLIS)
        val current = session
        afterExchange?.let { next -> main.postDelayed({ if (current == session) next(false) }, MESSAGE_HOLD_MILLIS) }
    }

    fun stop() {
        session++
        deleteSpeechFiles()
        failing = false
        isListening = false
        isBusy = false
        main.removeCallbacks(hide)
        releasePlayer()
        Island.hide()
    }

    private var failing = false

    /** Sends what was said as soon as it's over. Returns false if nothing was said or the session ended. */
    @SuppressLint("MissingPermission")
    private fun record(app: Context, current: Int, conversation: ((Boolean) -> Unit)?): Boolean {
        val minimum = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val recorder = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION, SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
            maxOf(minimum, FRAME_SAMPLES * 8),
        )
        val output = ByteArrayOutputStream()
        val frame = ShortArray(FRAME_SAMPLES)
        val bytes = ByteArray(FRAME_SAMPLES * 2)
        val hearing = Hearing()
        var frames = 0
        var early: EarlyQuestion? = null
        try {
            check(recorder.state == AudioRecord.STATE_INITIALIZED)
            recorder.startRecording()
            while (current == session && frames < MAX_FRAMES) {
                val read = recorder.read(frame, 0, FRAME_SAMPLES)
                if (read <= 0) break
                frames++
                var total = 0.0
                for (i in 0 until read) {
                    total += frame[i].toDouble() * frame[i]
                    bytes[i * 2] = frame[i].toByte()
                    bytes[i * 2 + 1] = (frame[i].toInt() shr 8).toByte()
                }
                output.write(bytes, 0, read * 2)
                val level = sqrt(total / read)
                Island.level = (sqrt(level) / 60).toFloat().coerceIn(0f, 1f)
                when (hearing.hear(level)) {
                    Hearing.Step.PAUSED -> early = EarlyQuestion(output.toByteArray()).also(background::execute)
                    Hearing.Step.SPOKE_ON -> {
                        early?.drop()
                        early = null
                    }
                    Hearing.Step.FINISHED -> break
                    Hearing.Step.NOTHING_SAID -> return false
                    Hearing.Step.GO_ON -> Unit
                }
            }
            if (!hearing.speaking || current != session) return false
            // Before the microphone is closed, which takes a moment. Posted first, so Thinking never replaces Speaking.
            main.post {
                if (current == session) {
                    Island.update(IslandMode.THINKING, "Thinking")
                    heardYou()
                }
            }
            val answer = Answer(app, current, conversation, output.toByteArray())
            early?.finish(answer) ?: background.execute { ask(answer) }
            early = null
            return true
        } finally {
            early?.drop()
            recorder.release()
            Island.level = 0f
        }
    }

    /** A short sound the moment recording ends, so the wait for the answer isn't silent. */
    private fun heardYou() {
        try {
            val tone = ToneGenerator(AudioManager.STREAM_MUSIC, HEARD_YOU_VOLUME)
            tone.startTone(ToneGenerator.TONE_PROP_BEEP, HEARD_YOU_MILLIS)
            main.postDelayed({ tone.release() }, HEARD_YOU_MILLIS + 150L)
        } catch (_: RuntimeException) {
            // Android has a limited number of these. Doing without the sound is fine.
        }
    }

    /**
     * What goes out during the pause at the end of a sentence. First the recording so far, so the server can start
     * hearing. Then the same again as the real question, with its last byte held back: the server can't act on that
     * before the byte arrives, and once the silence was long enough, nothing else is left to send.
     */
    private class EarlyQuestion(private val pcm: ByteArray) : Runnable {
        private val decision = CompletableFuture<Answer?>()
        private var finished = false

        @Volatile
        private var call: Call? = null

        fun finish(answer: Answer) {
            decision.complete(answer)
        }

        /** The user spoke on or stopped. */
        fun drop() {
            decision.complete(null)
            call?.cancel()
        }

        override fun run() {
            try {
                begin(Mitauri.prepareVoice(pcm)).execute().close()
                val question = begin(Mitauri.voiceQuestion(pcm) { (decision.join() != null).also { finished = it } })
                Mitauri.readAnswer(question) { decision.join()?.hear(it) }
                decision.join()?.over()
            } catch (_: Exception) {
                val answer = decision.join() ?: return
                // Without its last byte the server never acted on it, so asking again can't ask twice.
                if (finished) answer.over("Marlin is offline") else ask(answer)
            }
        }

        private fun begin(next: Call): Call {
            call = next
            if (decision.isDone && decision.join() == null) next.cancel()
            return next
        }
    }

    private fun ask(answer: Answer) {
        try {
            Mitauri.readAnswer(Mitauri.voiceQuestion(answer.recording), answer::hear)
            answer.over()
        } catch (_: Exception) {
            answer.over("Marlin is offline")
        }
    }

    /** Takes what the server sends back for one recording, each part as it arrives. */
    private class Answer(
        private val app: Context,
        private val current: Int,
        private val conversation: ((Boolean) -> Unit)?,
        val recording: ByteArray,
    ) {
        private val ended = SystemClock.elapsedRealtime()
        private val playback = Playback(app, current, conversation?.let { next -> { next(true) } }, ended)
        private var language = "en"
        private var answered = false
        private var firstVoice = false

        fun hear(event: JSONObject) {
            when {
                event.has("transcript") -> {
                    Log.i("Mitauri", "Voice timing: heard ${SystemClock.elapsedRealtime() - ended} ms after recording")
                    language = event.getString("language")
                    val heard = event.getString("transcript")
                    main.post {
                        if (heard.isNotBlank()) Mitauri.addHeard(heard)
                        else if (current == session && conversation == null) fail("I didn't catch that")
                    }
                }
                event.has("door") -> main.post { Door.command(app) }
                event.has("sentence") -> {
                    if (!firstVoice) {
                        firstVoice = true
                        Log.i("Mitauri", "Voice timing: first voice arrived ${SystemClock.elapsedRealtime() - ended} ms after recording")
                    }
                    playback.add(
                        event.getString("sentence"),
                        language,
                        event.optString("audio").takeIf { it.isNotEmpty() }?.let { Base64.decode(it, Base64.DEFAULT) },
                    )
                }
                event.has("reply") -> {
                    answered = true
                    val reply = event.getString("reply")
                    main.post {
                        // A reply you dismissed still lands in the chat, but opens nothing.
                        if (reply.isNotBlank()) Mitauri.addVoiceReply(reply, current == session)
                        playback.finishAdding()
                    }
                }
            }
        }

        /** Whatever the server sent or didn't, never stay stuck on Thinking. */
        fun over(problem: String = "The server needs a restart") {
            if (!answered) main.post { playback.breakOff(problem) }
        }
    }

    /** Plays sentences in order, each as soon as its voice is here. */
    private class Playback(
        private val app: Context,
        private val current: Int,
        private val then: (() -> Unit)? = null,
        private val ended: Long? = null,
    ) {
        // One thread keeps the order. Its own, so a voice that's slow to fetch only holds up its own answer.
        private val voices = ThreadPoolExecutor(0, 1, 5, TimeUnit.SECONDS, LinkedBlockingQueue())
        private var loggedStart = false
        private val ready = ArrayDeque<File>()
        private var added = 0
        private var played = 0
        private var opening = false
        private var playing = false
        private var complete = false
        private var failed = false
        private var problem: String? = null
        private val isCurrent get() = current == session

        /** audio is the voice if the server already sent it, as WAV or Ogg. Otherwise it gets fetched. */
        fun add(sentence: String, language: String, audio: ByteArray? = null) {
            val index = added++
            voices.execute {
                if (!isCurrent) return@execute
                try {
                    // No extension, because Android tells the format from the content.
                    val file = File(app.cacheDir, "speech-$current-$index")
                    file.writeBytes(audio ?: Mitauri.fetchSpeech(sentence, language))
                    main.post {
                        if (isCurrent) {
                            ready.addLast(file)
                            pump()
                        } else {
                            file.delete()
                        }
                    }
                } catch (_: Exception) {
                    main.post { skip() }
                }
            }
        }

        fun finishAdding() {
            complete = true
            pump()
        }

        /** The answer stopped in the middle. What's already here still plays, then the pill says so. */
        fun breakOff(message: String) {
            problem = message
            finishAdding()
        }

        private fun skip() {
            failed = true
            played++
            pump()
        }

        private fun pump() {
            if (!isCurrent) return
            if (!playing) {
                val next = upNext
                upNext = null
                if (next != null) play(next)
            }
            openNext()
            if (!playing && !opening && complete && played >= added) finish()
        }

        private fun finish() {
            val trouble = problem
            when {
                trouble != null -> fail(trouble)
                then != null -> then.invoke()
                failed -> fail("The answer is in the chat")
                // An answer with nothing to say, like "Wecker aus.", or a message that stays up for its own time.
                added > 0 || Island.currentMode == IslandMode.THINKING -> finishSoon()
                else -> isBusy = false
            }
        }

        /** Opening a voice takes a moment, so it happens off the main thread and while the one before still plays. */
        private fun openNext() {
            if (opening || upNext != null) return
            val file = ready.removeFirstOrNull() ?: return
            opening = true
            background.execute {
                val opened = open(file)
                main.post {
                    opening = false
                    when {
                        !isCurrent -> opened?.release()
                        opened == null -> skip()
                        else -> {
                            upNext = opened
                            pump()
                        }
                    }
                }
            }
        }

        private fun play(next: MediaPlayer) {
            playing = true
            Island.update(IslandMode.SPEAKING, "Speaking")
            requestFocus(app)
            releaseMediaPlayer()
            player = next
            val done = {
                // Only once, as a voice that can't start may also report an error.
                if (playing && player === next) {
                    playing = false
                    played++
                    pump()
                }
            }
            next.setOnCompletionListener { done() }
            next.setOnErrorListener { _, _, _ ->
                failed = true
                done()
                true
            }
            try {
                next.start()
                if (ended != null && !loggedStart) {
                    loggedStart = true
                    Log.i("Mitauri", "Voice timing: speaking ${SystemClock.elapsedRealtime() - ended} ms after recording")
                }
            } catch (_: IllegalStateException) {
                failed = true
                main.post(done)
            }
        }
    }

    /** Null for audio that can't be played, which shouldn't crash the app: the answer is still in the chat. */
    private fun open(file: File): MediaPlayer? {
        val opened = MediaPlayer()
        return try {
            opened.setAudioAttributes(speechAttributes)
            opened.setDataSource(file.path)
            opened.prepare()
            opened
        } catch (_: Exception) {
            opened.release()
            null
        } finally {
            file.delete() // The player keeps the open file, so nothing private stays on disk.
        }
    }

    // Spoken replies are private, so ones that were never played don't stay on disk either.
    private fun deleteSpeechFiles() {
        appContext?.cacheDir?.listFiles { file -> file.name.startsWith("speech-") }?.forEach { it.delete() }
    }

    private fun finishSoon() {
        isBusy = false
        deleteSpeechFiles()
        releasePlayer()
        Island.hide()
    }

    private val speechAttributes = AudioAttributes.Builder()
        // Not USAGE_ASSISTANT: that has its own volume, which the phone's buttons don't change.
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()

    private var audio: AudioManager? = null

    private fun requestFocus(app: Context) {
        if (focus != null) return
        val manager = app.getSystemService(AudioManager::class.java)
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(speechAttributes)
            .build()
        manager.requestAudioFocus(request)
        audio = manager
        focus = request
    }

    private fun releaseMediaPlayer() {
        player?.release()
        player = null
    }

    private fun releasePlayer() {
        releaseMediaPlayer()
        upNext?.release()
        upNext = null
        focus?.let { audio?.abandonAudioFocusRequest(it) }
        focus = null
    }
}
