"""Translate cue text using an installed Argos CTranslate2 model."""
import json
import re
import sys
from pathlib import Path

import ctranslate2
import sentencepiece


def translate(model, srt):
    if (model / "sentencepiece.model").is_file():
        tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(model / "sentencepiece.model"))
        encode = tokenizer.encode_as_pieces
        decode = tokenizer.decode
    else:
        from sacremoses import MosesTokenizer, MosesDetokenizer, MosesPunctNormalizer
        from subword_nmt.apply_bpe import BPE
        metadata = json.loads((model / "metadata.json").read_text())
        normalizer = MosesPunctNormalizer(lang=metadata["from_code"])
        tokenizer = MosesTokenizer(lang=metadata["from_code"])
        detokenizer = MosesDetokenizer(lang=metadata["to_code"])
        with (model / "bpe.model").open(encoding="utf-8") as codes:
            bpe = BPE(codes)
        def encode(text):
            return bpe.segment_tokens(tokenizer.tokenize(normalizer.normalize(text)))
        def decode(tokens):
            return detokenizer.detokenize(" ".join(tokens).replace("@@ ","").split())
    engine = ctranslate2.Translator(str(model / "model"), device="cpu")
    lines = srt.splitlines()
    fragments = {}
    jobs = []
    in_dialogue = False
    for index, line in enumerate(lines):
        if not line.strip():
            in_dialogue = False
        elif in_dialogue:
            parts = re.split(r"(<(?:/?(?:i|b|u)|/font|font\b[^>]*)>)",line,flags=re.I)
            fragments[index] = parts
            for slot in range(0,len(parts),2):
                if parts[slot].strip():
                    jobs.append((index,slot))
        elif " --> " in line:
            in_dialogue = True
    for offset in range(0,len(jobs),32):
        batch = jobs[offset:offset+32]
        tokens = [encode(fragments[i][slot].strip()) for i,slot in batch]
        for (index,slot), result in zip(batch,engine.translate_batch(tokens,beam_size=4)):
            part = fragments[index][slot]
            leading = part[:len(part)-len(part.lstrip())]
            trailing = part[len(part.rstrip()):]
            fragments[index][slot] = leading + decode(result.hypotheses[0]) + trailing
    for index,parts in fragments.items():
        lines[index] = "".join(parts)
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    source, target, text = json.load(sys.stdin)
    if not all(re.fullmatch("[a-z]{2,3}", code) for code in (source,target)):
        raise ValueError("Invalid translation language")
    root = Path(sys.prefix).parent
    sys.stdout.write(translate(root / f"{source}_{target}",text))
