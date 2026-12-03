# Art wallpapers

3,105 desktop wallpapers made from museum paintings, 16:9. Each one fills the screen and carries a small
caption at the bottom: who painted it, what it is called, when, and where it hangs.

![Four sample wallpapers](samples/samples.jpg)

One wallpaper at 2560 × 1440:

![One wallpaper with its caption strip](samples/full.jpg)

- **The paintings** are open-access paintings of four museums: The Metropolitan Museum of Art, the National
  Gallery of Art in Washington, the Rijksmuseum and the Cleveland Museum of Art. Only works that the museum itself
  marks as public domain or CC0 are in. No picture is AI-made, upscaled, restored or retouched.
- **The size**: 1,930 wallpapers are 3840 × 2160, the other 1,175 are 2560 × 1440. A wallpaper has the
  larger size only when the museum's photograph has those pixels; nothing is enlarged. A painting whose photograph
  is too small for 2560 × 1440 is left out.
- **The cut**: only paintings that are wider than high are in (1.2 to 2.6 times). A painting that is not 16:9
  loses a strip on two sides, up to a third of its height where it is nearly square; the tool keeps the part
  with the most detail and moves the cut so that no face it finds is cut. A face it does not find can still be
  cut. The photograph's black or white ground, a photographed frame and the sliver of canvas edge or
  frame that many museum photographs show at a side are cut away first (each side loses 0.5 %, up to 5 % where
  a straight line runs along it). Nothing is rotated, stretched, sharpened or recoloured; embedded colour
  profiles are converted to sRGB.
- **Left out**: arched, round and oval pictures, torn sheets, black-and-white photographs, paintings whose
  large faces do not fit the cut, and 445 works taken out by hand after looking at every wallpaper:
  triptychs and other panels in their frames, folding screens, fans, album leaves with their mounts or a
  strong fold, ovals in a painted mount, pages with text, several works in one photograph, pictures with a
  cut head, a cut painted border or large damage. `tools/exclude.csv` lists them with the reason.
- **The caption** is a light strip at the bottom, 6 % of the height. Line 1: artist, title, year, museum. Line 2:
  who the painter was, the life dates and the epoch, from Wikidata.
- **The packs** follow the [art sleep screens for the reMarkable](https://github.com/weyfy/remarkable-art-sleep-screens): the same paintings, sorted by fame
  (the number of Wikipedia languages that have an article on the painting, then on the painter). Pack 01 holds
  the best known, pack 10 the least. Pack 00 is a first selection of well-known works.

| Pack | Wallpapers | 3840 × 2160 | 2560 × 1440 | Among them |
|---|---|---|---|---|
| pack-00 | 230 | 194 | 36 | Aelbert Cuyp, Herdsmen Tending Cattle |
| pack-01 | 313 | 168 | 145 | Adam Willaerts, Battle for the Gold Staff (Dominion of the World) |
| pack-02 | 317 | 203 | 114 | Abraham Bloemaert, Moses Striking the Rock |
| pack-03 | 344 | 114 | 230 | Aelbert Cuyp, A Pier Overlooking Dordrecht |
| pack-04 | 340 | 223 | 117 | Abraham Bloemaert, Landscape with Fruits and Vegetables in the foreground |
| pack-05 | 362 | 241 | 121 | Abraham Mignon, Still Life with Fruit and Oysters |
| pack-06 | 355 | 248 | 107 | Abraham Daniëlsz. Hondius, The Deer Hunt |
| pack-07 | 307 | 209 | 98 | Abraham Beerstraten, The Blauwpoort in Leiden in the Winter |
| pack-08 | 278 | 171 | 107 | A.A. Lamb, Emancipation Proclamation |
| pack-09 | 75 | 0 | 75 | Andreas Altomonte, A Masked Ball in Bohemia |
| pack-10 | 184 | 159 | 25 | A. Hashagen, Ship "Arkansas" Leaving Havana |

`catalogue/pack-NN.csv` lists every wallpaper: file name, size, artist, title, year, the museum, its object
number and the address of its page, the licence, and what was cut. `catalogue/pack-NN.sha256` holds the checksum
of every JPEG; check an unpacked pack with `cd pack-NN && sha256sum -c ../catalogue/pack-NN.sha256`. Each JPEG
also names its painting and its source in its own EXIF fields.

## Download

Every file is a plain zip of JPEGs and unpacks on its own to `pack-NN/`.

| Pack | Files |
|---|---|
| pack-00 | [pack-00-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-00-1.zip) |
| pack-01 | [pack-01-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-01-1.zip) |
| pack-02 | [pack-02-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-02-1.zip) |
| pack-03 | [pack-03-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-03-1.zip) |
| pack-04 | [pack-04-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-04-1.zip) |
| pack-05 | [pack-05-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-05-1.zip) |
| pack-06 | [pack-06-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-06-1.zip) |
| pack-07 | [pack-07-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-07-1.zip) |
| pack-08 | [pack-08-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-08-1.zip) |
| pack-09 | [pack-09-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-09-1.zip) |
| pack-10 | [pack-10-1.zip](https://github.com/weyfy/art-wallpapers/releases/download/v1/pack-10-1.zip) |

Checksums of the zips: [SHA256SUMS](https://github.com/weyfy/art-wallpapers/releases/download/v1/SHA256SUMS).

## Use them

Unpack one or more packs and point your desktop's wallpaper setting at the folder; most desktops can change the
picture on a timer (GNOME, KDE, Windows "Slideshow", macOS "Shuffle"). On a screen that is not 16:9 choose "fill"
or "zoom"; the caption strip then stays at the bottom edge.

## Make your own

`tools/` holds the scripts that made all of this: see [tools/README.md](tools/README.md).

## Licences

The scripts: MIT, see [LICENSE](LICENSE). The paintings are in the public domain; the museums publish their
photographs of them as open access (CC0 or public domain), which is the condition for a work to be in this
collection. The catalogue names museum and object number for each picture, so every source can be checked.
Caption texts come from the museums' records and from Wikidata (CC0). The face finder is OpenCV's YuNet (MIT);
it only decides where the cut goes and changes no pixel. This project is not affiliated with any of the museums.
