# The tools

Python 3 with Pillow, NumPy and, for the faces, OpenCV (`pip install opencv-python-headless`) with the YuNet
model (233 KB, MIT; the head of `desk.py` gives the address and the checksum). The caption font is DejaVu Serif
(`/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf`). The scripts talk only to the museums' public APIs and
Wikidata, at one request a second for each museum.

```
python3 -I tools/desk.py list DATA --packs PACKS --source nga      # also: met, rijks, cleveland
python3 -I tools/about.py DATA/nga DATA/met DATA/rijks DATA/cleveland   # caption line 2 from Wikidata
python3 -I tools/desk.py make DATA --packs PACKS --source nga --faces yunet.onnx
python3 -I tools/desk.py verify DATA                               # reads every wallpaper, writes the catalogue
```

`PACKS` names the works and their packs: a folder with `pack-NN/catalogue.csv`, the files `catalogue/pack-NN.csv`
of the [art sleep screens](https://github.com/weyfy/remarkable-art-sleep-screens). `make` holds one museum file on the disk at a time and can be stopped
and started again. `--no-faces` cuts by detail alone. `DATA/exclude.csv` (source, source_id, reason) names works to
leave out by hand; `tools/exclude.csv` is the list used here. `python3 -I tools/test_desk.py` runs the offline tests.

`desk.py` is the wallpaper tool. `fetch.py`, `make.py`, `about.py` and `rank.py` are the sleep screens' scripts,
which it uses for the museum records, the caption and the cut.
