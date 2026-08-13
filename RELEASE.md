# Releasing Voltaire

Written 12 August 2026, from a read-only survey of the repo at `0b4b4d4`.

**The short version: this repo is already release-shaped.** GPL-3, a README with
screenshots and architecture, full Debian packaging with `postinst`, a systemd
user unit, a `.desktop` file, 121 commits, clean tree. That is more scaffolding
than most projects have when they announce. What follows is small.

Ordered by what would embarrass you soonest if a stranger hit it first.

---

## 1. The version is wrong in the README — fix before anything else

`pyproject.toml` and `voltaire/__init__.py` both say **1.1.4**.
`debian/changelog` says **1.1.4**. The README says **v1.0.2**, in two places:

- the Status line
- the install command: `sudo dpkg -i voltaire_1.0.2_all.deb`

The second is the one that bites. It is a command someone will copy and paste,
and it names a file the build does not produce — so the first thing a new user
does fails, before they have any reason to trust the project enough to debug it.

Worth making structural rather than fixing twice: have the README reference the
changelog for the version, or generate the install line at build time. A version
string maintained by hand in four places will drift again, and it drifts silently
because nothing tests a README.

## 2. Tag the releases

`git tag` returns nothing. Every version in `debian/changelog` exists in prose and
nowhere in the repository's history, so there is no way to check out 1.1.0 or to
see what changed between it and 1.1.4.

Tag at least the current version:

```
git tag -a v1.1.4 -m "Voltaire 1.1.4"
git push origin v1.1.4
```

Tags are also what GitHub hangs a Releases page off, which is where a `.deb`
attachment belongs — better than asking people to build one.

## 3. Rewrite "Status / What's Done" for a reader who has never seen the app

The opening is good already: a one-line pitch, then a screenshot grid. Keep it.

What follows is written for you. **"What's Done" is a builder's heading** — it
implies a list of what is *not* done, and a stranger reads it looking for the
catch. The same twenty bullets under **Features** say the opposite thing.

Two specifics while you are in there:

- **Lead with what makes it unusual, not with what it has.** Every battery tool
  has a percentage and a graph. Two things here are rare, and both are in the UI
  already: the history legend has a third colour for **"AC state uncertain"**,
  and the process list is captioned **"proxy for battery impact"** rather than
  claiming to measure battery drain per process. An app that tells you when it
  does not know is a genuinely different pitch in this category. Say so.
- **"Because you shouldn't need to install a compiler toolchain to see a battery
  graph"** is the best line in the repo. It should not be buried next to the
  Philosophy section — it is the whole positioning.

## 4. Say what it runs on

The README says daily use on a ThinkPad X13 Gen 6. It should also say, plainly:

- which distributions the `.deb` is known to install on
- GTK4 / Libadwaita version floor
- that it reads `/sys/class/power_supply/` directly, so hardware that reports
  nonsense there will show nonsense here
- what happens on multi-battery machines (if untested, say untested)

Hardware variety is the whole risk surface of this app. It is also the one thing
a public release actually buys you: strangers with batteries you do not own.

## 5. Decide what "released" means

Three separate decisions, easy to conflate:

- **Public repo.** One click. Costs nothing, no obligation implied.
- **A Releases page with a built `.deb`.** Makes it installable by people who
  will not clone a repo. Small work.
- **Announcing it** — r/linux, r/gnome, Hacker News. This is the one that
  generates issues, and the only one worth thinking about before doing.

The first two can happen tomorrow without committing to the third.

## 6. Issue-handling posture, before the first issue

Decide now, while it is abstract:

- Are you accepting pull requests, or is this source-available and finished?
- A one-paragraph "Contributing" note answering that will save more time than
  it costs. "Bug reports welcome, feature requests probably not" is a complete
  and respectable answer.
- An issue template asking for laptop model, distribution, and the contents of
  `/sys/class/power_supply/BAT0/uevent` will turn most bug reports into
  something diagnosable on the first round trip.

---

## What is NOT needed here

Worth stating, because Daybook's release conversation set a bar that does not
apply to this app.

Voltaire has no threat model worth writing. It holds no secrets, has no
authentication, and no deployment context changes its security properties. The
worst plausible bug shows someone an incorrect percentage. None of the work that
makes releasing an encrypted finance app serious — a threat model, rate limiting
for the exposed case, a README honest about what it does not defend against —
has any analogue here.

The one real obligation is that it reads `/sys` on hardware you do not own, and
the honest mitigation is item 4: say what you have tested and do not imply more.

---

## Estimate

Items 1 and 2 are under an hour together. Item 3 is an evening if you enjoy it,
half that if you do not. Items 4–6 are decisions plus a few paragraphs.

**One evening for a good release. Twenty minutes for a defensible one** — fix the
version, tag it, flip the repo public.
