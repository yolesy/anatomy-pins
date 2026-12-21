# Anki pin quiz – run locally

1. pip3 install zstandard pillow
2. python3 build.py "/Users/yoles/Desktop/1 - MedSchool/שנה א'/RUNI_Functional_Anatomy_Ofir.apkg" .
   (writes data.json + packs/ next to index.html; ~3 min)
3. python3 -m http.server 8000   →  open http://localhost:8000

Re-run step 2 whenever you export a newer version of the deck.
Works with any Image Occlusion Enhanced deck.
