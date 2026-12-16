#!/usr/bin/env bash
# Beauté sur une vidéo DÉJÀ détourée (workflows « Replace Green Screen Background » et « vidéos longues ») :
# yeux bleu clair + peau trop orange adoucie, rien d'autre ne bouge. Son gardé tel quel. Jamais bloquant : si la retouche
# échoue, la vidéo d'origine est gardée (avertissement).
# Usage : beaute_passe.sh <video.mp4> <fps>     Env : EYES (75), EYE_COLOR (bleu_clair), PEAU (douce), BEAUTE (oui|non)
set -uo pipefail
V="$1"; FPS="${2:-30}"
[ "${BEAUTE:-oui}" = non ] && { echo "Beauté désactivée (variable BEAUTE_AUTO = non)."; exit 0; }
[ -s "$V" ] || { echo "::warning::Beauté : $V introuvable."; exit 0; }
if [ ! -x beauty-venv/bin/python ]; then
  python3 -m venv beauty-venv
  beauty-venv/bin/pip install --quiet "mediapipe==1.1.1" || beauty-venv/bin/pip install --quiet mediapipe \
    || { echo "::warning::MediaPipe impossible à installer : vidéo gardée sans yeux bleus."; exit 0; }
  beauty-venv/bin/python -c "import cv2, numpy" 2>/dev/null || beauty-venv/bin/pip install --quiet numpy opencv-contrib-python-headless
fi
M=models; mkdir -p "$M"
test -s "$M/face_landmarker.task" || curl -fsSL --retry 3 -o "$M/face_landmarker.task" \
  "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task" || true
test -s "$M/selfie_multiclass_256x256.tflite" || curl -fsSL --retry 3 -o "$M/selfie_multiclass_256x256.tflite" \
  "https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_multiclass_256x256/float32/latest/selfie_multiclass_256x256.tflite" || true
WH=$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$V"); W=${WH%x*}; H=${WH#*x}
[ -n "$W" ] && [ -n "$H" ] || { echo "::warning::Beauté : taille de $V illisible, vidéo gardée telle quelle."; exit 0; }
D="${V%.mp4}.beaute.mp4"
if beauty-venv/bin/python scripts/beauty.py --src "$V" --w "$W" --h "$H" --fps "$FPS" --sans-vert true --skin 0 \
     --eyes "${EYES:-75}" --eye-color "${EYE_COLOR:-bleu_clair}" --peau "${PEAU:-douce}" --models "$M" --out "$D.v.mp4" \
   && [ -s "$D.v.mp4" ]; then
  if ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 "$V" | grep -q .; then
    ffmpeg -nostdin -y -v error -i "$D.v.mp4" -i "$V" -map 0:v:0 -map 1:a -c copy -shortest "$D" || { rm -f "$D" "$D.v.mp4"; echo "::warning::Beauté : remontage du son raté, vidéo d'origine gardée."; exit 0; }
    rm -f "$D.v.mp4"
  else mv "$D.v.mp4" "$D"; fi
  mv "$D" "$V"; echo "✓ Beauté : yeux ${EYE_COLOR:-bleu_clair} ${EYES:-75} %, peau ${PEAU:-douce} — $V"
else
  rm -f "$D.v.mp4"; echo "::warning::Beauté en échec : vidéo gardée sans yeux bleus (le détourage, lui, est fait)."
fi
exit 0
