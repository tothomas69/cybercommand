# Train a "Hey Friday" wake word

The voice service listens for a wake word with openWakeWord. It ships with a
"hey jarvis" model. There is no ready-made model for "hey friday", so you train
one. When you add the trained model, "hey jarvis" also continues to work.

Training takes approximately one hour, and most of that time is waiting. You
do not record your voice: the notebook makes thousands of synthetic voice clips
and trains a small model (approximately 200 KB) from them.

## Why Google Colab

Training needs a GPU and the openWakeWord tool chain. The openWakeWord project
gives a ready-made notebook for Google Colab, and the free Colab GPU is
sufficient.

## What you need

- A Google account.
- Approximately one hour.

## Train the model

1. Open the openWakeWord training notebook:
   <https://colab.research.google.com/drive/1q1oe2zOyZp7UsB3jJiQ1IFn8z5YfjwEb>
   (the "Training New Models" link in the openWakeWord README).
2. Sign in with your Google account.
3. Select **Runtime → Change runtime type**, select **T4 GPU**, then select **Save**.
4. In the first form, set the target word to `hey friday`.
5. Run the first cell, which plays a sample of the phrase. Listen to the sample.
   - If it says "hey friday" correctly, continue.
   - If it does not, change the spelling to make it sound correct (for example
     `hey fry day`), and run the cell again.
6. Keep the default training settings for your first model.
7. Select **Runtime → Run all**. If Colab shows a warning about the notebook
   source, select **Run anyway**.
8. Wait until all cells are complete (30 to 60 minutes). Keep the browser tab
   open.
9. The last cell downloads the model. If your browser does not download it,
   open the **Files** panel (folder icon on the left), find the `.onnx` file in
   `my_custom_model/`, and select **Download**.

Use the `.onnx` file. The voice service cannot use the `.tflite` file.

If a cell fails while it installs packages, select **Runtime → Restart session**,
then **Run all** again.

## Install the model for a local voice service

These steps are for `voice/run-local.sh`. Run them from the repository root.

1. Rename the file to `hey_friday.onnx`.
2. Move it to this location:

   ```bash
   mkdir -p voice/.models/wake
   ```
   ```bash
   mv ~/Downloads/hey_friday.onnx voice/.models/wake/
   ```
3. Stop the voice service (Ctrl+C in its terminal), then start it again:

   ```bash
   voice/run-local.sh
   ```

   `run-local.sh` finds the file and loads it together with `hey_jarvis`.
4. Say "Hey Friday". The voice log shows a line similar to:

   ```
   Wake word 'hey_friday' detected (score 0.82)
   ```

## Adjust the sensitivity

The detection threshold is `WAKE_WORD_THRESHOLD`. The default is `0.5`.

| Problem | Do this |
|---|---|
| Friday does not hear "Hey Friday" | Decrease the threshold (try `0.4`, then `0.3`). |
| Friday wakes on the TV or on other speech | Increase the threshold (try `0.6`, then `0.7`). |

To try a value, start the service like this:

```bash
WAKE_WORD_THRESHOLD=0.4 voice/run-local.sh
```

The threshold applies to all wake models. If "hey friday" is still unreliable
after you adjust it, train again with more examples and more training steps,
or with a higher false-activation penalty if it wakes too often.

## Install the model in the voice container

1. Copy `hey_friday.onnx` to `${VOICE_DATA_DIR}/models/wake/` on the GPU host
   (the folder that `deploy/examples/voice/docker-compose.yml` mounts at `/models`).
2. In the `cybernet-voice` service, add this environment variable (it is in the
   example file as a comment):

   ```yaml
   - WAKE_WORD_MODEL=hey_jarvis,/models/wake/hey_friday.onnx
   ```
3. Redeploy the stack.

## How it works

- `WAKE_WORD_MODEL` accepts a comma-separated list of models. Each item is a
  built-in openWakeWord name or the path to an `.onnx` file. Any model in the
  list can wake Friday.
- "hey friday" and "friday" are in the default `WAKE_PHRASES`, so the service
  removes them from the start of what you said before it sends the text to
  Friday.
