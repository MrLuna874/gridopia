# Gridopia

Turn the computers you already own into one small render farm and job runner. One computer keeps the queue. The others take jobs, run them, and send the results back.

![The Gridopia dashboard, with three machines sharing work from three projects](dashboard.jpg)

- **One click renders a Blender scene.** Drop in a `.blend` file. Your machines split the frames, redo any that fail, and join them into a video.
- **Your files come to you.** Finished videos and files can be saved to a folder on one of your computers.
- **It stays out of your way.** Set a computer to work only while nobody is using it. Its jobs freeze when you come back, and go on when you leave.
- **Jobs go to the right machine.** Gridopia times each kind of job on each machine and picks the one that should finish soonest. It skips machines without the graphics card or program a job needs.
- **Watch everything live.** See each machine's load, memory, temperature and disk space, and which Claude Code, Codex and Antigravity sessions are working or stuck.
- **Ask in plain words.** An optional AI team turns "render frames 1 to 200, but leave my laptop free" into jobs. Use plans you already have, pay by use with a limit, or run a local model.
- **Risky commands wait for you.** Commands written by an AI run locked in their own folder with no internet on Mac and Linux, and ask first if they need more. You can answer from your phone.
- **Nothing to install but Python.** No database, no containers, no packages. Phone alerts are the one exception.

> [!WARNING]
> Gridopia runs commands on your computers. **Anyone with the dashboard password can run anything on every connected machine**, as the user who started it there. Keep it on a private network, and never put it on the open internet. See [Security](#security).

## What you need

- **Python 3.9 or newer** on every machine.
- **[Tailscale](https://tailscale.com)** on every machine, if you have more than one. The server only listens on its own computer and, if you ask it to, on its Tailscale address.
- **The programs your jobs use**, such as Blender or FFmpeg, on the machines that should run them.

| | Server | Takes jobs | Lock for new commands |
|---|---|---|---|
| macOS | Yes | Yes | Yes |
| Linux | Yes | Yes | Yes, with `bubblewrap` |
| Windows | Yes | Yes | No, so new commands ask first |

This is a young project. So far it has run on an Apple laptop, an Ubuntu machine and a Windows PC with an AMD card. The code for NVIDIA cards is there, but has not been tested.

## Start it

1. On the computer that stays on:

   ```bash
   git clone https://github.com/MrLuna874/gridopia.git
   cd gridopia
   python3 server.py --tailscale
   ```

   On Windows, use PowerShell:

   ```powershell
   git clone https://github.com/MrLuna874/gridopia.git
   cd gridopia
   py server.py --tailscale
   ```

   To try it on one computer first, leave out `--tailscale`. Without Git, choose **Code > Download ZIP** at the top of this page, unzip it and open that folder instead.

   Everywhere else in this guide, write `py` instead of `python3` on Windows. If it doesn't know `py`, write `python`.

2. Open the address it prints and sign in. The password is in `data/secrets.json`.
3. Click **Connect a machine** and run the line it shows on each computer, including the server if it should do work. That connects it, and starts it by itself from then on. The code in the line works once, for 15 minutes.
4. Click **Render a scene** and choose a Blender file. No Blender? Click **Add a job** and try `echo hello > out/hello.txt`. The file shows up under **Review**.

Options for `agent.py`. The reporter keeps its own copy in `~/.gridopia/`, and changes apply the next time it starts:

| Option | What it does |
|---|---|
| `--name studio` | Names the machine, or renames it later |
| `--slots 2` | Runs two jobs at once |
| `--takes cpu,metal` | Limits the kinds of job: `metal` is Apple graphics, `optix` NVIDIA, `hip` AMD |
| `--agents off` | Doesn't show this machine's AI sessions in the dashboard |
| `--startup off` | Stops starting by itself. `on` brings it back |

**To start the server at boot on Linux**, change the user, folder and name in the two `.service` files, copy them to `/etc/systemd/system/`, then run `sudo systemctl enable --now gridopia-server`. The other file does the same for the reporter, if you would rather not have it run under your sign-in. On a Mac or Windows, start the server again yourself after a restart.

**To update**, run `git pull` on the server and restart it. Then open **Machines** and click **Update**. Each machine finishes its jobs, checks that the new reporter starts there, then switches to it. If it doesn't start, the machine keeps the old one and says why. Reporters from before December 25, 2026 can't do this, so run the line from **Connect a machine** on those once.

## Use a computer only when it is free

Click a machine and choose **Use it only when nobody is there**. Gridopia then leaves it alone while somebody uses it:

- Its jobs freeze within a few seconds of the first key or mouse movement, and go on where they stopped once it has been left alone for 5 minutes.
- A job that stays frozen for 10 minutes starts again on another machine, if one is free and allowed to run it.
- A frozen job uses no processor or graphics power, but keeps its memory.
- On Windows, a full-screen game, video or presentation counts as using it. On a Mac, only the keyboard, mouse and trackpad count, so a video doesn't.
- It works on Mac and Windows. Linux can't tell, so the choice isn't offered there.

## Render a scene

Click **Render a scene**, choose a `.blend` file, and pick the frames. Gridopia does the rest:

1. **Checks the file** in Blender. If textures are not packed or physics is not baked, it says so and waits for you.
2. **Tries one frame on each free machine** to learn the pace, then cuts the rest into pieces of about 90 seconds.
3. **Does failed pieces again**, up to three times, on another machine if there is one. A machine that fails twice without finishing anything is left out. If a machine drops out, only the piece it was working on is done again.
4. **Joins the frames** into an MP4. You can also download all the frames.

Good to know:

- Only Blender is needed, on each machine that should help. Use the same version everywhere if you can: a file saved in a newer version may not open in an older one.
- In Blender, choose **File > External Data > Pack Resources** and save first, so the textures come along.
- It picks the graphics card for Cycles by itself, or the processor on machines without one.
- Frames are 8-bit PNG. The video has no sound.
- Scripts inside the scene are not run.
- Each machine keeps a copy of the scene for up to two days, so it isn't sent again for every piece.

## Save finished files to a folder

Finished files stay on the server until you download them. To also have them saved on one of your computers, open **Storage**, go to **Finished files**, pick the computer and the folder, and click **Save**. The folder is tried right away, so you know at once if it doesn't work.

- Each project gets its own folder. A render sends its video, or its frames if there is no video. A job sends the files it made, in a folder of their own if there are several.
- **Nothing is ever replaced.** If the name is taken, the new file becomes `name (2)`.
- If that computer is off or asleep, the files wait on the server and are saved when it comes back.
- If a file can't be saved, for example because the disk is nearly full, it stays on the server. You get an alert, and **Try again** is under Storage.
- On a Mac, use a folder of its own such as `~/Gridopia`. macOS blocks Desktop, Documents, Downloads and other drives unless you give permission.
- The server keeps its own copy until you remove the project.
- To send something that finished earlier, open it and click **Save to**.

Jobs sent by a project's AI are left out, because it collects its own.

## Jobs

A job is one command. It runs in its own empty folder, next to any files you attach. Whatever it writes to `out/` is sent back, checked, and shown under **Review**. Use the command style of the machine it runs on: `sh` on Mac and Linux, `cmd` on Windows.

You can add jobs from the dashboard or from the command line:

```bash
python3 submit.py --project shorts --on metal --file scene.blend "blender -b scene.blend -o out/f_#### -F PNG -s 1 -e 24 -a"
```

To run Blender yourself, for anything **Render a scene** doesn't cover:

- Pack textures into the scene first (**File > External Data > Pack Resources**), since only attached files travel.
- Cycles uses the graphics card only if you ask. Add `-- --cycles-device METAL`, `HIP` or `OPTIX` to the very end.
- One job runs on one machine.

For a progress bar, a command can print `PROGRESS 0.4` or `40%`. Blender jobs with `-s` and `-e` get one by themselves.

### Where a job goes

1. Machines that lack a program the command starts are ruled out. Gridopia looks for Blender, FFmpeg, Node.js, Git, Docker, Ollama, Claude Code, Codex and Antigravity.
2. If the same kind of job ran before, the machine that should finish it soonest gets it. Commands in one project that differ only in their numbers count as the same kind, and Blender jobs are timed per frame. A machine that never ran it gets one try.
3. If the fastest machine is busy but would still finish sooner than a free one, the job waits for it.
4. If nobody has run it before, the machine with the most free power gets it.

Open a job to see why it went where it did.

### When something goes wrong

- **A command fails:** it goes to Review with its last output.
- **A machine disappears:** after 45 seconds its jobs go back in the queue. A job that loses its machine three times is marked failed.
- **The server restarts:** running jobs carry on and report when it returns.
- **You need a machine back:** *Reserve* lets it finish what it has. *Take offline* stops its jobs and moves them elsewhere.

## Ask the AI

This part is optional. Type what you want under **Ask AI** and attach any files. Three AIs share the work, and you choose the model for each:

- **Orchestrator:** plans the jobs, picks machines, splits big work, and asks you if something is unclear.
- **Reviewer:** reads each new command and its scripts before they run. If it has doubts, the job waits for your yes.
- **Fixer:** works out why an AI's job failed and tries again, twice at most.

There are three ways to supply them:

| | How | Cost |
|---|---|---|
| **A plan you have** | Sign in to Claude Code, Antigravity or Codex on the server. Antigravity and Codex also need Linux with `bubblewrap` | Uses your plan's limits. Stops at 40 requests a day, which you can change |
| **Paid by use** | Add an OpenRouter or Anthropic key in the dashboard. An Anthropic key also needs Claude Code on the server | Never past your monthly limit, which starts at nothing. Claude's costs are estimates, so set a limit with the company too |
| **Your own machine** | Install [Ollama](https://ollama.com) and a model on any connected machine | Free, but it uses that machine's memory and graphics card |

Check that your provider's terms allow the use you have in mind. Antigravity can't be picked as the orchestrator, because Google's rules let it help other AIs but not run them.

**What is sent out:** your request, the names and details of your machines, projects and recent commands, and the text files and output of new or failed commands. Scenes, pictures and videos are not sent. With a local model, nothing leaves your machines.

## Let a project's AI send jobs

The AI working in one of your projects, such as Claude Code, can send its own jobs and collect the results.

1. Open the project in the dashboard and choose **Connect its AI**.
2. Click **Make a key** and follow the steps it shows on the computer where that AI works.
3. The AI reads `python3 ~/.gridopia/gridopia.py --help` and does the rest.

A key only opens its own project. It can't approve anything, or see your own jobs or other projects. Its new commands run locked in, and risky ones wait for your yes.

**Blender on Windows:** Windows has no lock, so a scene the project hasn't used before waits for your yes there. To skip that for one project, click it, then **Its AI > Stop asking about renders**. This is off until you turn it on.

- It covers only a job that sends one `.blend` file and draws it. Scripts, other files and other commands still ask.
- Scripts inside the scene stay off, and any other places it would save to are removed before it renders.
- A harmful scene could still use a flaw in Blender to reach your files. Leave this off for a project that uses scenes from people you don't trust.

## Hours

The **Hours** page shows how long each machine and project was busy over the last 24 hours, 7 days, 30 days, or since the start.

- **Machines** count time with at least one job running, so two jobs at once count once.
- **Projects** add up their machines: two machines working for an hour count as two hours. Jobs with a label are listed under theirs.
- Failed, cancelled and repeated tries count, since the machine was busy with them. Waiting, paused jobs and sending files don't.
- A machine that drops out is counted up to its last report.
- Deleting old results or removing a project keeps the time. A removed project's time shows without its name.

## Backups and old results

The server backs up its queue, history and settings once a day, checks the copy, and keeps the last 14 days in `data/backups`. You can see the last one, make one now, or download it under **Storage**. If you save finished files to a folder, a copy also goes there once a week, because a backup on the same disk is lost if that disk dies.

A backup leaves out the results themselves, the dashboard password, the machine key and your AI keys.

To put a backup back, stop the server, run this next to `server.py` as the account the server runs as, then start the server again:

```bash
python3 server.py --restore gridopia-2026-12-25.zip
```

The queue it replaces is set aside in `data`, not deleted. Projects that had unfinished jobs come back paused, because that work may have been done since. Resume them on the first page.

**Old results** stay until you remove their project. To have them deleted by themselves, pick a time under **Storage**, from 7 days to a year. It first shows how much that deletes right away. It never deletes:

- unfinished work
- anything still in Review, so approve or dismiss what you are done with
- anything that still has to be saved to your folder

Deleted results can't be brought back, because backups don't hold them.

## Phone alerts

You get an alert when a job needs your yes, when jobs start failing, when a longer project finishes, when a machine drops out in the middle of a job, when an AI session stops with an error, and when a disk is nearly full.

1. Install the `cryptography` package for Python on the server.
2. Run `tailscale serve --bg 8420` there, and start `server.py` with `--https` followed by the address it prints. Only your Tailscale devices can open it, but its name appears in the public list of web certificates.
3. Open that address on your phone, and choose **Turn on here** under **Approvals**. On an iPhone, first tap **Share > Add to Home Screen** and open it from there.

Alerts are encrypted, so the company that delivers them can't read them.

## Security

- **The dashboard password is the key to every machine.** Its holder can run any command and approve any job. Keep `data/` private.
- **A one-time code** from **Connect a machine** hands a new computer the machine key. It works once, for 15 minutes.
- **The machine key** lets a computer join and be given jobs, along with the files attached to them.
- **Don't run it as root or an administrator.** Jobs run as the user who started the reporter.
- **Jobs you write yourself are not locked.** They run like any command you type. Tick **I didn't write this command** for ones you found or were given.
- **The lock** uses the Mac's built-in sandbox, or bubblewrap on Linux. It stops a command from writing outside its folder, using the internet and reading personal files. It doesn't limit memory, processor time or disk space. Each reporter tests its lock when it starts, and gets no locked jobs if the test fails.
- **If you allow a job, it runs without the lock.** Reading a command only decides when to ask you, and a command can hide what it does.
- **Traffic** is encrypted by Tailscale. The server itself speaks plain HTTP.
- **AI sessions:** each reporter reads the end of the session files that Claude Code and Codex keep, and sends your server only the title, folder name, state, times and the kind of thing it is doing, such as "running a command", never what was said, which command or which file. For Antigravity it reads the app's own list of conversations. Turn it off with `--agents off`.

Nobody has audited this code. If you find a security problem, please report it privately under the repo's **Security** tab instead of opening an issue.

## Files

| File | What it is |
|---|---|
| `server.py` | Keeps the queue, hands out jobs, stores results, serves the dashboard |
| `agent.py` | The reporter that runs on each machine |
| `dashboard.html` | The dashboard |
| `upkeep.py` | Daily backups, putting one back, and deleting old results if you ask for it |
| `hours.py` | How long each project and machine was busy |
| `scenes.py`, `in_blender.py` | Render a scene. The second one runs inside Blender |
| `submit.py` | Adds a job from the command line |
| `gridopia.py` | Lets a project's AI send jobs |
| `ai.py`, `rules.py`, `alerts.py` | The AI team, the rules for asking first, and phone alerts |
| `test.py` | Checks everything with throwaway machines, in about a minute (Mac or Linux) |

Results stay in `data/store/` until you remove their project under **Storage**, or choose there to have old ones deleted.

## Credit

The dashboard's layout started from a screenshot of Ben Davis's Columbia, a system for the same kind of job. All of the code here is separate.

## License

[MIT](LICENSE)
