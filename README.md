# fpp-plugin-fseqcheck

Checks a playlist before the show, on FPP 9.x and 10.x. For every sequence in it, on this player and on each MultiSync remote:

- **Is the file there?** Including `Name-HOSTNAME.fseq`, which a remote plays in place of `Name.fseq`.
- **Does it have data for all of that system's output channels?** If not, the missing channels are listed.
- **Can it be read, and is it the same render as the player's copy?**

It only reads. Python 3 standard library: nothing to pip install, nothing to compile.

## Web page

**Status/Control → FSEQ Checker.** Pick a playlist, or *All playlists*, and press **Check**.

| Result | Meaning |
|---|---|
| Problem | the file is missing, damaged, or has no data for some output channels |
| Warning | the remote's copy has a different length or frame rate than the player's, or was saved from xLights at a different time. It says which copy is older |
| Not checked | the system didn't answer, has a UI password, or isn't FPP |

Under **All sequences**, "Not output by any system" lists channels in the player's file that no system outputs. That is often just a gap between controllers in xLights. It is only shown when every system could be checked.

## What is checked

- Lead in, main and lead out, *Sequence* and *Sequence + Media* entries, and sub-playlists. Disabled entries are skipped. Dynamic entries, and sequences started by an FPP Command or script, are not looked at.
- Remotes are the systems in remote mode that FPP has discovered, plus any typed into the MultiSync remotes list.
- Output channels are what each system's own fppd reports. fppd joins ranges less than about 1025 channels apart, so a small gap between two outputs counts as needed. xLights' FPP Connect uses the same ranges when it uploads.
- fppd reports channels 1-8 when a system has no outputs. Those systems are checked for the files only.
- ESPixelStick: files only, and only while this player is idle, because asking one about a file stops its playback.
- Falcon and other non-FPP controllers in remote mode are listed but can't be checked.

## Command line

```bash
cd /home/fpp/media/plugins/fpp-plugin-fseqcheck/scripts
./fseqcheck.py "Main Playlist"
./fseqcheck.py --all --csv report.csv
```

Exit code: `0` everything is OK, `1` something is a problem, a warning or not checked, `2` the check could not run.

## API

Under `/api/plugin/fpp-plugin-fseqcheck/`:

| Method | Endpoint | |
|---|---|---|
| POST | `check` | `{"playlist":"Main Playlist"}` or `{"all":true}` |
| GET | `status` | progress and results |
| POST | `stop` | stop the running check |
| GET | `results.csv` | last check as CSV |

The last result is kept in `media/plugindata/fpp-plugin-fseqcheck/`.
