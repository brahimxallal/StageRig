# Third Hand guide

To install Third Hand, see the [README](../README.md).

- [On stage](#on-stage)
- [Songs](#songs)
- [Filming with a second phone](#filming-with-a-second-phone)
- [Connecting a phone](#connecting-a-phone)
- [Your saved rig](#your-saved-rig)
- [Updates](#updates)
- [Uninstall](#uninstall)
- [AbletonOSC and older versions](#abletonosc-and-older-versions)

## On stage

- **Stage:** pads are grouped by the keyboard that plays them. Tap a sound to play it. A new sound is armed before the old one is disarmed. The row below has **Layer** and **Queue**. With Layer each tap adds a sound or turns it off, and Queue holds a sound until you tap Go, press Space or use a pedal on CC 66.
- **Save these sounds** keeps the sounds that are on with their levels, sends and rack macros. Tracks are matched by name, so reordering them in Live is fine. To delete one, open **Settings**, then **Edit names and saved sounds**.
- **Mixer** shows the active backing track, instruments, audio tracks, groups, returns and Main. Scroll sideways for more channels. Each channel has its fader with Live's own dB values, a dB meter beside it, Solo and Mute. **Reverb** and **Delay** above it are the first two sends of your set, with the names they have there. Slide a finger up or down on one to turn it. **Pan and FX** opens pan, Arm, more sends, the instrument's own controls and **Delete track** inside that channel, and **Close** puts them away. Delete track asks first and rests while Live plays. While something is on Solo, the **Mixer** tab says so, and a tap on it takes you to that channel. A channel whose sound is on says **On**. Tap **Unlock Main** before changing the output level. It locks again after 10 seconds without a touch. A fader moves only after your finger crosses its current position, so levels don't jump. What you change in Live shows on the phone at once.
- **The dB meter** shows how loud a channel is, left and right: green, yellow from -6 dB, red from 0 dB. A line keeps the highest level for a moment.
- **Move faders together:** hold a track name, then tap the other names. Now one of their faders moves them all, and the balance between them stays. **Done** below the channels ends it.
- **Undo** and **Redo** below the channels are Live's own, for every change in your set, a deleted track too. They wait while Live records or a finger holds a fader.
- **Auto Write**, beside them, is off at first. Then a fader only changes the level, also while you record. Turn it on, and Live writes your moves into the song while it records. If a move has stopped automation that was there before, **Re-enable automation** brings it back.
- **Transpose:** one key for every keyboard, up to 11 semitones up or down, with **−** and **+** in the top bar of every tab.
- **Octave:** each keyboard has its own **−** and **+** above its sounds, up to 4 octaves up or down. Third Hand finds the keyboards from your Live set.
- **Play, Record and the camera** are at the bottom of **Stage**. There they take the whole song. **Songs** has Play and Record too, for the part you choose on a chart.
- **Record:** one tap. The take starts at the beginning of the song, or at the playhead if you choose, and stops at the end of the song or when you press Stop. It then plays back, with **Keep** or **Redo**. After Redo you hear only the new take. The last four takes you replaced or deleted can come back. Their copies are on muted tracks named **Third Hand kept**, and older copies go by themselves. If Live has no room for a copy, Third Hand says so before it records. If you look at the Session view in Live, the take goes into free slots of your armed tracks while the song plays along. The sync mark in **Record settings**, a screen flash and a click, helps you line up a video from your own camera.
- **Takes:** open **Songs**, **Record settings** and **Takes** for every take of the song. Takes from version 2.1.0 or before stay in your Live set, but not in this list. **Play** or **Watch** brings one back into the song, and you choose Keep or Redo again. Under **More** you change its name or delete it. A deleted take is only muted in Live, and **Undo** brings it back.
- **Band view:** a second QR code gives your band a read-only page with the current section, chords and beat.
- **Songs:** type a title. The recording downloads by itself, joins your open Live set and shows its chords.
- **Sections:** jump between the locators in your Live set, change their order and add chords or notes. Open them from the menu next to the search field on **Songs**. **Saved parts** keeps the sounds for each part of a song, so one tap brings the next part.
- **Panic:** tap it twice, or hold it for a moment. It stops playback, disarms MIDI tracks and sends sustain off and all notes off to the MIDI output chosen for AbletonOSC.

### How transpose works

Third Hand puts one of Live's Pitch effects, named **Third Hand Pitch**, at the start of each sound you arm. It sets the pitch before it arms the next sound. Your own Pitch effects stay as they are, and Drum Racks are never shifted. The key and octaves are saved in your Live set, and for each song on this PC.

- Tap the value twice to reset it.
- Third Hand adds the effect by itself in Live 12.3 or newer. In older versions, put a Pitch effect at the start of each track first.
- MIDI clips on those tracks go through the same effect, so changing the key also changes how they play back.

The phone screen stays on while Third Hand is open. On a normal `http` connection this starts with your first tap. If the network drops, the phone says so within about 10 seconds and reconnects by itself.

## Songs

Open **Songs**, type a title and tap **Get**. Typing mistakes are fine, and a link works too. Third Hand finds the recording, downloads it and puts it into your open Live set. You can play it right away. Its beats and chords follow while Live stands still, and the chart fills by itself. The row shows how far a song is, and a thin line on the **Songs** tab shows a download from everywhere else.

- **Your set keeps playing.** A new song joins on Third Hand's own track, muted, with one silent bar in front. When you tap **Play**, Live takes the song's tempo and bars and starts it. Once the new song is on, Third Hand removes its own track of the song before. It keeps the track if you changed something on it, if you recorded takes to it, if the song is on your open list, or if version 2.1.0 or older put it there.
- **Newest on top.** Every song you type is in one list. Tap a title to read its chords, also while another song plays.
- **Short titles.** What uploaders add to a title is left out, and a live or acoustic recording says so below its name. **Song settings** shows the whole title.
- **Wrong recording?** Open the chart, then **Song settings** and **Wrong song?** to choose another one.
- **Delete a song:** open its chart, then **Song settings**, and tap **Delete song** twice. It leaves every list, Live and this PC. If you recorded takes to it, Third Hand asks once more, and the takes stay in Live, muted.
- You can mute instruments, change the key, and type your own chord over a wrong one. To practice slower, stop and use **Practice tempo** in **Song settings**. A few quick taps add up, and a song that isn't open yet opens first. **Original** brings the tempo back.
- **Choose a part.** Tap its name above the chords. Its bars open right below: drag across the waveform, or tap where the part starts and where it ends. **−1 bar** and **+1 bar** move the end you touched last. Tap **All** for the whole song again.
- **My view** writes the chords for your instrument or for a capo. It changes nothing in Live.
- **Rehearse and record.** Check the bars and times above the waveform. Tap **Play once**, or **Loop** to hear it again and again, then **Record**. You don't have to stop first. The take uses the same range. Tap **Balance** to make the song louder or quieter while its chart stays open. **Open Mixer** in it leads to all other levels.
- **If a new song takes a while**, watch the progress label. When its chords are there, **Song settings** shows how long each step took.
- Chords, key, tempo and sections are estimates, so check them before a gig.
- A saved song opens again without internet.
- Songs can be up to 12 minutes long, 15 minutes from a link.

The menu next to the search field has the rest: edit the list, make more lists, put all songs into Live at once, and copy a list to a USB drive. Open that drive on another PC with the portable `ThirdHand.exe`. Once a song is copied you can pull the drive out.

### What gets downloaded

New songs need a Windows x64 PC. The first time a phone opens **Songs**, Third Hand gets its download tools by itself, about 170 MB. Muting instruments needs one more file of 136 MB. The first time you turn on the camera, it gets MediaMTX, 29 MB, which takes the live picture of the camera phone. `THIRD-PARTY-NOTICES.txt` lists each part and its license.

Searches go to YouTube, and so does what you type in the song field, for suggestions. You can turn that off on the PC: open **Songs**, the menu, **This PC**, then **Online search**. The audio itself is processed on your PC. Only use audio you have permission to download, because YouTube's terms restrict downloading.

## Filming with a second phone

1. On the phone you play with, tap **Camera** at the bottom of **Stage** and then **Turn on the camera**. Windows asks once on the PC to allow the connection. The Third Hand window on the PC has the same under **Camera**.
2. Scan the code with the phone that will film. It has to be in the same network as the PC. Over Bluetooth a video needs a long time, so a Wi-Fi or a hotspot is better.
3. An iPhone asks once whether to trust your PC, because the camera page comes from there and not from the internet. The setup page has three steps for that: get a profile, install it, and turn it on in the settings. Without the profile, Safari warns you. Tap **Show Details**, then **visit this website**. Then allow the camera.

From then on, Record films the take as well. The button on **Stage** says **Ready** once the phone can film, **Connect** while it does not answer, and **Check** when something is wrong. Tap it to see what. If you tap Record while the phone isn't ready, a sheet opens with the code, the address and a PIN. It closes by itself when the camera is ready. **Record without it** goes on without a video. The camera starts first, so the video covers the whole take. An iPhone needs iOS 16.4 or newer, and the page has to be open in Safari itself. From the Home Screen, some versions of iOS take the camera away.

The camera phone shows in big letters where the take is, so you can read it from your instrument: **READY** with the size it films in, **COUNT-IN**, **REC** with the time, **UPLOADING**, **EDITING** with the step, **SAVED & READY**, and **RECONNECTING…** while the PC does not answer. With the back camera these letters look away from you. Then the phone you play with says the same.

The camera films in 4K (3840 x 2160) at 30 pictures a second. The page tries that out before it says READY. If the camera or the phone can't do it, it films in Full HD, and both the phone and the Third Hand window say so.

The video gets to the PC in one of two ways, and Third Hand picks the better one by itself:

- **Live.** The PC writes the video down while the phone films, so all of it is there when the take is over. Third Hand counts on that only after the whole picture has arrived for a few seconds. If the network is gone for more than eight seconds in a take, the video ends there, and Third Hand says so. After a video with a gap, the next one comes in pieces.
- **In pieces.** The phone films by itself and sends the video while it films and afterwards. If the Wi-Fi drops, it films on and sends the rest later, so keep its page open until it says SAVED & READY. In a slow Wi-Fi the picture gets less sharp but none is left out. While the Wi-Fi is gone, the phone's memory holds at least a minute of 4K. After that the video ends early, and Third Hand says so.

Nothing is stored on the phone.

After Stop, the take opens on the phone you play with. You see the camera's picture, hear Live's sound, and choose one of three edits. A tap shows it at once:

- **Normal** never moves. There is only a short fade at both ends.
- **Downbeats** comes a little closer on the first beat of some bars. Tap it again for other bars.
- **Studied** moves from the first picture on, arrives on a downbeat after about three seconds, follows the phrases of the song and short bursts of notes you play, is closest on the strongest downbeat, and ends as wide as it began.

All moves are slow and go to the middle of the picture, never closer than 1.2 times. The sound, the notes and the bars of this take decide when. Studied follows research on music videos, on zooms that make people feel sick, and on what Instagram says about its ranking. Nobody has measured whether it brings more viewers.

Meanwhile the PC makes the finished video, 1080 x 1920 for a phone screen. A phone that can't show 4K opens that one instead. **Save video** loads it onto the phone you play with, and the phone that filmed gets it by itself: keep its page open, tap **Save video** there, and choose Save Video or the app you post with. If you hear the sound too early or too late, tap **Sound not in time?** and move it. Third Hand remembers that for the next takes.

After **Keep**, a line on every tab follows the video until you save or close it. **Auto-Master** makes the sound louder and puts you in front, **Raw** is what Live played. If you change the take in Live afterwards, **Re-capture audio** lets Live play it once more for the new sound.

Everything lands in `Videos\Third Hand`: the camera's video, Live's sound, the same sound made as loud as other videos with `master` in its name, and the finished video with `cover` in its name. Five minutes in 4K take up to 1.5 GB. Third Hand never changes or deletes the first two, so clear the folder yourself now and then. If you delete a take, its videos move to the folder **Deleted takes** next to the others. The Third Hand window shows how much is in it, and filming needs 5 GB free. The finished video is made by the download tools, so only Windows makes it. While Live plays or records it waits, and after a restart it goes on.

To get Live's sound, Third Hand records Live's output on an extra track named Third Hand sound, and each instrument, the song and the effects on tracks named Third Hand part. It removes these tracks once the files are copied. If Live has no room for the first one, you still get the camera's video.

**Test the camera** in the same place films up to five minutes and shows what arrived: size, pictures a second, missing pictures, and whether the Wi-Fi was fast enough.

We tested filming with Chrome's test picture and a stand-in for Live. An earlier version filmed five minutes in 4K with a real iPhone, with 2 of 9019 pictures missing. This one films in another way, so test the camera once before you count on it. Nobody has tried it with a real Live yet.

The camera page uses an encrypted connection with a certificate that your PC makes for itself. It can film, send its videos and load the finished ones, and nothing else. The profile makes an iPhone trust such certificates for addresses in home networks and for the name of your PC, never for a website, and the key for them stays on the PC. To take it back, delete the profile on the iPhone in **Settings**, **General**, **VPN & Device Management**.

If your PC and the phone use Tailscale, turn on MagicDNS and HTTPS Certificates under DNS on its website. Then the camera page needs no profile.

## Connecting a phone

| Connection | Setup |
| :--- | :--- |
| Wi-Fi | Phone and PC are in the same private network. |
| Wi-Fi of the PC | For places without one. Click **Make a Wi-Fi for phones** in the Third Hand window. |
| Hotspot of a phone | Turn it on and connect the PC to it. |
| USB | Turn on USB tethering, on an iPhone Personal Hotspot. |
| Bluetooth | The slowest way. Turn on Bluetooth tethering, on an iPhone Personal Hotspot, and pair the phone with the PC. In Windows 11, open the phone in the Bluetooth settings, click **Join** next to Personal Area Network and choose **Access point**. In Windows 10, click the phone with the right mouse button under Devices and Printers and choose **Connect using**, then **Access point**. |

### No Wi-Fi where you play

Then the PC opens a small Wi-Fi of its own. It needs no internet, no router and no phone plan, and several phones can be in it.

1. Click **Make a Wi-Fi for phones** in the Third Hand window. If the PC already has another network, the button is under **Other ways to connect, and repairs**.
2. Scan the first code with your phone and join the Wi-Fi. It is called Third Hand and two more characters.
3. As soon as the phone is in, the window shows the second code. Scan it too, and Third Hand opens.

The Wi-Fi has no internet. If the phone asks about that, stay connected. If the page doesn't open, turn off mobile data on the phone, because some phones prefer it to a Wi-Fi without internet. Your saved songs work, and a new one needs internet on the PC.

From then on it is there without a click. Where the PC finds no other network with a router or a phone, it opens the same Wi-Fi again after about 20 seconds, and a phone that was in it once can join by itself. A mixer or an audio interface on a cable doesn't stop it. Back in another network it goes by itself, as long as nobody has played in it for ten minutes. **Turn off this Wi-Fi** in the window ends all that. **Forget paired devices** gives it a new name and password.

The PC needs a Wi-Fi card that can do this, and Wi-Fi has to be turned on in Windows. Not every card can. The window says so then, and the hotspot of your phone is the other way. The hotspot of Windows can't be on at the same time.

**No QR scanner?** In the Third Hand window on the PC, open **Can't scan? Connect manually**. Type the address in the phone's browser and enter the PIN. The PIN changes each time Third Hand starts, and works while that window is open and for 5 minutes after.

**"No internet connection" bar on Android:** Chrome shows this bar when the phone has no internet, and Third Hand can't hide it. Turning on mobile data should remove it, but in the Wi-Fi of the PC some phones then lose the page.

The controller QR code and PIN give full control, so keep them private. **Forget paired devices** in the pairing window disconnects every phone and makes new codes. The connection is not encrypted by Third Hand. In the Wi-Fi of the PC and in a private Wi-Fi with a password, the Wi-Fi itself encrypts it.

## Your saved rig

Your saved sounds, songs and settings are in `rig_data.json` next to Third Hand. A copy of the last good version is kept as `rig_data.json.bak`. **Export rig** and **Import rig** are in **Settings**, under **More settings**.

## Updates

Third Hand installed with **ThirdHand-Setup.exe** keeps itself up to date:

- **It looks** once a day while it runs, but not while something plays. The first look is a day after you first open its window on the PC. It asks GitHub for the public list of Third Hand releases. Without an answer it tries again an hour later.
- **It downloads** a newer Setup from this project's releases on GitHub. It waits until nothing plays, records or is being prepared and no phone was touched for a minute, and it stops when Live starts to play.
- **It installs** when you quit Third Hand with **Quit** while Live is closed, or when Live has been closed and no phone connected for five minutes. In that second case Third Hand comes back by itself. While Live is open, nothing is installed. With Live closed, **Update now** in the window does it at once.

Before Setup runs, Third Hand compares its size, its SHA-256 and the version inside it with what GitHub lists for that release. Setup then starts the new version once as a test, and replaces the old one only if that works. If an update fails, the version you have stays in use. Third Hand tries the same file once more on another day, and after that its window tells you how to install it yourself. Your rig, songs, lists, recordings and paired phones stay as they are.

This protects you from a damaged or exchanged download. Third Hand trusts this project's GitHub account, so it can't protect you if somebody takes over that account.

If you run a final version, you get only final versions. If you run a beta, you get newer betas until the final version is out.

The portable **ThirdHand.exe** doesn't replace itself. It looks in the same way and shows a link when a newer version is out.

The requests name Third Hand and have no version number, and nothing about you, your PC or your Live set. The download address has the version that is fetched. GitHub sees your internet address, like any website you open.

To turn all of this off, open **Updates itself** in the window on the PC and choose **Turn off**. In a portable copy it is called **Looks for new versions once a day**. Turning it on again looks at once.

Apart from this, Third Hand goes online only for songs: for the download tools, for suggestions while you type, for the songs you get, and to see now and then whether YouTube can be reached. **Online search** on the PC turns that off. Demo mode never goes online.

## Uninstall

Uninstalling removes Third Hand, the download tools, the cache and the phones' pairing keys. Your work stays:

| What | Where |
| :--- | :--- |
| Recordings | `Music\Third Hand` |
| Videos | `Videos\Third Hand` |
| Song list, your chords and lists | `%LOCALAPPDATA%\StageRig\library` |
| Saved rig | `rig_data.json` in the Third Hand folder |
| Lists you took along | `Third Hand Setlists` on the drive or in Documents |

If you used version 2.0 or older, the first two and the last one can still be called StageRig, and so can the folder of an installed copy. Third Hand goes on using them.

Delete those folders yourself if you want everything gone. With the portable version, delete `ThirdHand.exe` and the folders above.

## AbletonOSC and older versions

Third Hand installs its AbletonOSC script in your User Library. If you have changed that script yourself, Third Hand leaves it alone until you choose Repair, and then it keeps a backup. If Ableton Live is open during an update, Third Hand asks you to close it and then finishes the update.

**Coming from 2.0, when this was called StageRig:** 2.0 can't install this version by itself, because the name of the file changed. Run ThirdHand-Setup.exe once. It replaces the old program and its shortcuts, and keeps your rig, songs, recordings, pairing and settings. With the portable version, put `ThirdHand.exe` into the folder of `StageRig.exe` and delete the old file. Third Hand still recognises the tracks and effects that 2.0 made in your Live sets. If you pinned StageRig to the taskbar or made your own shortcut, make it again. If you once allowed `StageRig.exe` in Windows Security, allow `ThirdHand.exe` there too.

**From the portable version to Setup:** the first install looks beside Setup, on your Desktop and in Downloads, and starts with the rig and the paired phones of the portable copy. That copy stays as it is. If it is somewhere else, use **Export rig** there and **Import rig** in the installed one.

**Coming from version 1:** run Setup. It quits the old copy, looks for it beside Setup, on your Desktop and in Downloads, and brings your saved rig along. The old EXE is renamed to `StageRig.exe.bak`. If you kept version 1 in another folder, move Setup into that folder first.
