"""Runs a local voice model in its own process. Prints JSON."""
import json
import os
import sys
import wave

import numpy
import sherpa_onnx


def threads():
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def samples(path):
    with wave.open(path) as reader:
        return numpy.frombuffer(reader.readframes(reader.getnframes()), numpy.int16).astype(numpy.float32) / 32768


def speakers(sound, parts, voices, count):
    """Who speaks when, as [start, end, number]."""
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=parts), num_threads=threads()),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=voices, num_threads=threads()),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=int(count) or -1, threshold=.5), min_duration_on=.2, min_duration_off=.5)
    if not config.validate():
        raise ValueError("The speaker models cannot be read")
    result = sherpa_onnx.OfflineSpeakerDiarization(config).process(samples(sound))
    return [[round(part.start, 3), round(part.end, 3), part.speaker] for part in result.sort_by_start_time()]


if __name__ == "__main__":
    print(json.dumps({"speakers": speakers}[sys.argv[1]](*sys.argv[2:])))
