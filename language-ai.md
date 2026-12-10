Here's what I recommend: a voice tutor made of three parts. Speech recognition and text-to-speech each run on the CPU, and the language model uses the GPU plus system RAM.

The setup
Part	Pick	Runs on	Why
Hearing you (speech → text)	Kotoba-Whisper bilingual	GTX 1650 or CPU	A Whisper model trained specifically for Japanese. The bilingual version handles Japanese and English, which is ideal while you're learning and mixing the two. The standard v2.0 is about 6x faster than Whisper large-v3 with similar accuracy, and its file is 1.5 GB.
The tutor (language model)	Qwen 3.6 35B-A3B (Q4, most of it in RAM)	1650 + 32 GB RAM	A summer-2026 roundup calls it the top general pick for Japanese, and it's the same model family you've been using for coding. Only 3B of its 35B parameters are used per word, so it can run mostly from system RAM.
Faster fallback tutor	Qwen 3.5 4B (Q4, ~2.7 GB)	Fits entirely on the 1650	The top-scoring small model on the Nejumi Japanese leaderboard. Much faster replies, but weaker explanations.
Speaking (text → speech)	AivisSpeech (Style-Bert-VITS2) for Japanese, plus Kokoro for English	CPU	Built by the Japanese community, with good pitch accent and intonation, and no GPU needed. Japanese voices mispronounce English, so English explanations go to Kokoro instead.
What to expect on this hardware
These are my estimates; I haven't measured them, since I can't reach your server from here.

Qwen 3.6 35B-A3B: about 6–10 tok/s. DDR3 is the limit: every word has to read about 1.8 GB from RAM. That's slower than on your main PC, but about as fast as Japanese is spoken. The tutor can start talking after its first sentence instead of waiting for the full reply.
Qwen 3.5 4B: about 30–40 tok/s, since it stays entirely on the GPU. Replies are snappy, but grammar explanations will be less reliable.
The 1650's 4 GB is tight: speech recognition plus the 4B model may not fit on it together. With the big model, most of the 4 GB goes to the parts of the model that are used for every word, so speech recognition runs on the i7. Its 8 threads handle short spoken sentences in a couple of seconds.
My recommendation: start with Qwen 3.6 35B-A3B. For learning a language, correct Japanese and accurate explanations matter more than speed. A 4B model will sometimes explain grammar wrongly and sound confident doing it, which is the worst outcome when you can't spot the mistake yourself. Use the 4B model for casual conversation practice if the big one feels too slow. Switching between them is just a model change in Ollama.

How you'd talk to it
Quickest to try: Open WebUI on the server. It connects to Ollama and has a voice call mode with built-in Whisper and support for other speech engines. You'd use it from a browser on your PC or phone.
Inside Unix: create a "Japanese tutor" project with tutor instructions, such as your JLPT level, furigana on kanji, gentle corrections, and English explanations. Then add voice to the app, which the model plan already lists as a later step. More work, but it all ends up in one app.
Alternative: the server could hand the language model off to your main PC over your home network whenever that PC is on, which would be much faster. It's more to set up, so I'd only do it if the server proves too slow.

Two questions before I plan the setup
What OS is the server running (Linux or Windows)? This changes how Ollama, the speech services and the GPU drivers get installed.
Where will you talk to it: a browser on your PC, your phone, or the Unix app?
Once you answer, I can add a "Japanese tutor" section to the model plan with install steps and a tutor prompt.

Sources:

Qualiteg Japanese LLM rankings (Nov 2026)
Qualiteg rankings (July 2026)
Japanese LLMs compared (Apr 2026)
Classmethod: local LLMs, summer 2026
Kotoba-Whisper v2.0
Kotoba-Whisper v2.0 for faster-whisper
Kotoba-Whisper bilingual
Japanese TTS notes: Irodori, Style-Bert-VITS2, AivisSpeech
Best local TTS without a GPU
Kokoro local setup