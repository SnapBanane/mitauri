# Exports German Kokoro voices to ONNX for the server, which then needs no PyTorch. Run it once on a laptop:
#
#   uv venv --python 3.12 /tmp/kokoro && . /tmp/kokoro/bin/activate
#   uv pip install --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match \
#       'torch==2.8.*' onnx onnxruntime transformers loguru num2words huggingface_hub \
#       'kokoro @ git+https://github.com/semidark/kokoro@b96fef95e6a746495f92443fac7c688f90fc57fc' \
#       'misaki[de] @ git+https://github.com/semidark/misaki@6d252a2e02f3b030f22f56686f1a73786c16ffc8'
#   python scripts/export-kokoro.py out
#   rsync -a out/ SERVER:.local/share/mitauri/voices/kokoro/
#
# Each voice becomes NAME.onnx (tokens, style, speed -> 24 kHz audio) and NAME.bin (its 510 style rows), next to the
# shared config.json with the phoneme vocabulary. Revisions are pinned, so the same files come out every time.
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort
import torch
from huggingface_hub import hf_hub_download
from kokoro.model import KModel, KModelForONNX
from misaki.de import DEG2P

VOICES = {  # name: Hugging Face repo, revision, weights, voicepack. All Apache-2.0.
    "thorsten": ("Thorsten-Voice/Kokoro", "734e593d320a3d876bede7020f773dfd481a0cc7", "model.pth", "voices/thorsten.pt"),
    "martin": ("kikiri-tts/kikiri-german-martin", "1e9dcd16ed48fda0a7a1f62e5e37130a5fdf10d9",
               "kikiri_german_martin_ep10.pth", "voices/martin.pt"),
}
CONFIG = ("Thorsten-Voice/Kokoro", "config.json", "734e593d320a3d876bede7020f773dfd481a0cc7")  # Kokoro-82M's, unchanged


class Exportable(torch.nn.Module):
    def __init__(self, model: KModel):
        super().__init__()
        self.model = KModelForONNX(model)

    def forward(self, tokens, style, speed):
        audio, _ = self.model(tokens, style, speed[0])
        return audio.reshape(-1)


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(exist_ok=True)
    config = hf_hub_download(CONFIG[0], CONFIG[1], revision=CONFIG[2])
    shutil.copy(config, out / "config.json")
    vocab = json.loads(Path(config).read_text())["vocab"]
    phonemes = DEG2P()("Guten Morgen. Es ist 7:30 Uhr und draußen sind 12 Grad.")[0].replace("ʏ", "y")
    tokens = torch.LongTensor([[0, *[vocab[c] for c in phonemes if c in vocab], 0]])
    for name, (repo, revision, weights, voicepack) in VOICES.items():
        model = KModel(repo_id="hexgrad/Kokoro-82M", config=config, model=hf_hub_download(repo, weights, revision=revision),
                       disable_complex=True).eval()
        pack = torch.load(hf_hub_download(repo, voicepack, revision=revision), map_location="cpu", weights_only=True)
        style = pack[tokens.shape[1] - 3].reshape(1, -1)  # the row for this many phonemes, padding not counted
        speed = torch.tensor([1.0])
        with torch.no_grad():
            reference = Exportable(model)(tokens, style, speed).numpy()
        torch.onnx.export(Exportable(model).eval(), (tokens, style, speed), str(out / f"{name}.onnx"),
                          input_names=["tokens", "style", "speed"], output_names=["audio"],
                          dynamic_axes={"tokens": {1: "n"}, "audio": {0: "len"}}, opset_version=17, dynamo=False)
        pack.numpy().reshape(510, 256).astype("float32").tofile(out / f"{name}.bin")
        session = ort.InferenceSession(str(out / f"{name}.onnx"), providers=["CPUExecutionProvider"])
        audio = session.run(None, {"tokens": tokens.numpy(), "style": style.numpy(), "speed": speed.numpy()})[0]
        # The model adds random phase noise, so lengths must match and samples only come close.
        assert len(audio) == len(reference), (name, len(audio), len(reference))
        print(f"{name}: {len(audio) / 24000:.2f} s, same length as PyTorch, {(out / f'{name}.onnx').stat().st_size >> 20} MB")


main()
