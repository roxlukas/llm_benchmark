import sys
import types
import unittest
from unittest import mock

import requests

try:
    import mysql.connector  # noqa: F401
except ImportError:  # the tests never touch the database; let them run without the driver
    sys.modules['mysql'] = types.ModuleType('mysql')
    sys.modules['mysql.connector'] = types.ModuleType('mysql.connector')

import export_json as ex  # noqa: E402


class ApiModelTests(unittest.TestCase):
    def test_api_names(self):
        for name in ['z-ai/glm-5.3-flash', 'openai/gpt-oss-120b', 'deepseek/deepseek-v4.1-flash-1017']:
            self.assertTrue(ex.is_api_model(name), name)

    def test_ollama_names(self):
        for name in ['qwen3.8:27b', 'alibayram/smollm3:latest', 'hf.co/speakleash/Bielik-11B-v3.2-Instruct-GGUF:Q6_K',
                     'speakleash/bielik-11b-v3.1-instruct:Q6_K', 'qwen4-35b-a3b-ud-iq4_xs']:
            self.assertFalse(ex.is_api_model(name), name)


class ParseHfWeightsTests(unittest.TestCase):
    def test_quantized_repo(self):
        info = {
            'siblings': [
                {'rfilename': 'model-00001-of-00002.safetensors', 'size': 40_000_000_000},
                {'rfilename': 'model-00002-of-00002.safetensors', 'size': 25_000_000_000},
                {'rfilename': 'original/model.safetensors', 'size': 99_000_000_000},  # duplicate copy, skipped
                {'rfilename': 'config.json', 'size': 1000},
            ],
            'safetensors': {'total': 116_829_156_672, 'parameters': {'BF16': 2, 'U8': 3}},
            'config': {'model_type': 'gpt_oss', 'quantization_config': {'quant_method': 'mxfp4'}},
        }
        self.assertEqual(ex.parse_hf_weights(info), {
            'params_b': 116.829156672, 'size_bytes': 65_000_000_000, 'quantization': 'MXFP4', 'family': 'gpt_oss'})

    def test_dominant_dtype_without_quantization_config(self):
        info = {'siblings': [{'rfilename': 'a.safetensors', 'size': 10}],
                'safetensors': {'total': 5, 'parameters': {'BF16': 4, 'I64': 1}}, 'config': {}}
        self.assertEqual(ex.parse_hf_weights(info)['quantization'], 'BF16')

    def test_empty_answer(self):
        self.assertEqual(ex.parse_hf_weights({}),
                         {'params_b': None, 'size_bytes': None, 'quantization': None, 'family': None})


class ApiModelWeightsTests(unittest.TestCase):
    def test_skips_local_models_without_network(self):
        with mock.patch.object(ex, 'openrouter_hf_ids') as ids:
            self.assertEqual(ex.api_model_weights(['qwen3.8:27b']), {})
            ids.assert_not_called()

    def test_openrouter_down_keeps_export_going(self):
        with mock.patch.object(ex, 'openrouter_hf_ids', side_effect=requests.exceptions.ConnectionError('x')):
            self.assertEqual(ex.api_model_weights(['z-ai/glm-5.3-flash']), {})

    def test_closed_model_and_hf_error_are_skipped(self):
        weights = {'params_b': 1.0, 'size_bytes': 2, 'quantization': 'BF16', 'family': 'x'}

        def hf(repo):
            if repo == 'broken/repo':
                raise requests.exceptions.HTTPError('404')
            return weights

        with mock.patch.object(ex, 'openrouter_hf_ids', return_value={'a/open': 'org/open', 'b/broken': 'broken/repo'}), \
                mock.patch.object(ex, 'hf_weights', side_effect=hf):
            out = ex.api_model_weights(['a/open', 'b/broken', 'c/closed', 'local:tag'])
        self.assertEqual(out, {'a/open': ('org/open', weights)})


if __name__ == '__main__':
    unittest.main()
