package com.example.g2glasses

import android.content.Context
import android.util.Log
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.example.g2glasses.pipeline.AsrEngine
import com.example.g2glasses.pipeline.MetricsFormat
import com.example.g2glasses.pipeline.TranslationPipeline
import com.example.g2glasses.pipeline.WavFormat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith
import java.io.DataInputStream

/**
 * Opt-in recorded-audio benchmark using the real Android ASR and translation pipeline.
 * No Activity, microphone, or glasses connection is required.
 *
 * Arguments: benchmarkEngine=vosk|parakeet, benchmarkWarmups=0,
 * benchmarkRepetitions=1 (defaults for the latter two).
 * One STARTUP event precedes the batches. BENCHMARK_BEGIN/END delimit each batch;
 * split multi-batch logs before passing them to the single-batch scorer.
 */
@RunWith(AndroidJUnit4::class)
class BenchmarkTest {
    @Test
    fun runBenchmark() {
        val args = InstrumentationRegistry.getArguments()
        val engineArg = args.getString("benchmarkEngine")
        // Do not download/load models during the ordinary instrumentation test suite.
        assumeTrue("Pass -e benchmarkEngine vosk or parakeet to opt in", engineArg != null)
        val engine = when (engineArg) {
            "vosk" -> AsrEngine.VOSK
            "parakeet" -> AsrEngine.PARAKEET
            else -> error("Unsupported benchmarkEngine: $engineArg")
        }
        val warmups = countArg(args.getString("benchmarkWarmups"), 0, 0..10)
        val repetitions = countArg(args.getString("benchmarkRepetitions"), 1, 1..100)
        val context = InstrumentationRegistry.getInstrumentation().targetContext.applicationContext
        val files = (1..12).map { "tts_${it.toString().padStart(2, '0')}.wav" }
        val actual = context.assets.list("test").orEmpty()
            .filter { it.endsWith(".wav", ignoreCase = true) }.sorted()
        assertEquals("Unexpected bundled WAV dataset", files, actual)
        for (file in files) {
            val header = ByteArray(MetricsFormat.WAV_HEADER_BYTES)
            context.assets.open("test/$file").use { DataInputStream(it).readFully(header) }
            val problem = WavFormat.problem(header)
            assertTrue("Invalid WAV $file: $problem", problem == null)
        }

        // JUnit runs on the instrumentation thread; the pipeline must run on Android's main thread.
        // Keeping the JUnit thread separate lets main-thread callbacks and coroutine collectors run.
        val incomplete = runBlocking {
            withContext(Dispatchers.Main) {
                val pipeline = TranslationPipeline(
                    context = context,
                    stt = engine.create(context),
                    sourceLang = "pt",
                    targetLang = "en",
                )
                val failures = mutableListOf<String>()
                try {
                    withTimeout(180_000L) { pipeline.prepare() }
                    for (batch in 1..warmups) {
                        failures += runBatch(context, pipeline, files, "warmup", batch)
                    }
                    // A failed warm-up invalidates the run; preserve its log but do not measure.
                    check(failures.isEmpty()) { "Warm-up missing captions: $failures" }
                    for (batch in 1..repetitions) {
                        failures += runBatch(context, pipeline, files, "measured", batch)
                    }
                } finally {
                    pipeline.release()
                }
                failures
            }
        }
        assertTrue("Missing or empty translated captions: $incomplete", incomplete.isEmpty())
    }

    private suspend fun runBatch(
        context: Context,
        pipeline: TranslationPipeline,
        files: List<String>,
        phase: String,
        batch: Int,
    ): List<String> {
        val engine = pipeline.engineName
        val failed = mutableListOf<String>()
        var processed = 0
        Log.i(TAG, "BENCHMARK_BEGIN\t$engine\t$phase\t$batch\t${files.size}")
        for (file in files) {
            val captions = context.assets.open("test/$file").use { wav ->
                withTimeout(60_000L) { pipeline.runWav(file, wav) }
            }
            processed++
            if (captions.isEmpty() || captions.any { it.source.isBlank() || it.english.isBlank() }) {
                failed += "$phase/$batch/$file"
            }
        }
        Log.i(TAG, "BENCHMARK_END\t$engine\t$phase\t$batch\t$processed\t${failed.size}")
        return failed
    }

    private fun countArg(value: String?, default: Int, allowed: IntRange): Int {
        val count = if (value == null) default else value.toIntOrNull()
        require(count != null && count in allowed) { "Invalid batch count: $value (allowed: $allowed)" }
        return count
    }

    companion object {
        private const val TAG = "Metrics"
    }
}
