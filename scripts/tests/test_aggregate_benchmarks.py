"""Regression tests for pooled Android benchmark statistics and validation."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aggregate_benchmarks import keyed, same, stats, summarize


def clip(name, reference, prediction, audio, ms):
    from score_metrics import wer, cer
    return dict(file=name, reference_source=reference, source_prediction=prediction,
                reference_english='Hello', english_prediction='Hello',
                source_cer=cer(reference,prediction), source_wer=wer(reference,prediction),
                chrf=100.0, audio_s=audio, asr_wall_s=ms/2000,
                asr_rtf=ms/2000/audio, pipeline_ms=ms,
                pipeline_rtf=ms/1000/audio, caption_count=1)


def caption():
    return dict(queue_ms=1, translation_ms=10, post_asr_ms=11)


class AggregateTests(unittest.TestCase):
    def test_weighted_rtf_uses_total_duration(self):
        rows=[clip('a','olá','olá',1,100),clip('b','olá','olá',3,900)]
        result=summarize(rows,[caption(),caption()])
        self.assertAlmostEqual(result['weighted_pipeline_rtf'],.25)
        self.assertAlmostEqual(result['pipeline_rtf_mean'],.2)

    def test_corpus_wer_not_mean_sentence_wer(self):
        rows=[clip('a','olá','oi',1,100),clip('b','a loja vai fechar','a loja vai fechar',2,200)]
        result=summarize(rows,[caption(),caption()])
        self.assertEqual(result['word_errors'],1)
        self.assertEqual(result['reference_words'],5)
        self.assertAlmostEqual(result['corpus_wer'],.2)

    def test_repeated_files_not_unique_clips(self):
        rows=[clip('a','olá','olá',1,100),clip('a','olá','olá',1,200)]
        result=summarize(rows,[caption(),caption()])
        self.assertEqual(result['clips'],2)
        self.assertEqual(result['unique_clips'],1)
        self.assertIsNone(result['corpus_bleu'])

    def test_pooled_percentiles_and_sample_sd(self):
        result=stats([10,20,30,40],'ms')
        self.assertAlmostEqual(result['ms_p95'],38.5)
        self.assertAlmostEqual(result['ms_p50'],25)
        self.assertAlmostEqual(result['ms_sample_sd'],12.909944487358056)
        self.assertIsNone(stats([1],'ms')['ms_sample_sd'])

    def test_duplicate_or_missing_keys(self):
        for rows in ([{'id':'a'},{'id':'a'}],[{'id':'a'}]):
            with self.assertRaises(ValueError):
                keyed(rows,'id',['a','b'],'fixture')

    def test_nonfinite_measurements(self):
        self.assertFalse(same('nan',0))
        with self.assertRaises(ValueError):
            stats([1,float('inf')],'ms')


if __name__=='__main__': unittest.main()
