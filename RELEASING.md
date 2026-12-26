# Releasing Voltaire

The repeatable procedure, distilled from the 1.1.4 release (August 2026).
Follow it top to bottom; every version string below is written once, in step 1.

Lessons already paid for, baked into the steps: the README said 1.0.2 for
months because versions were maintained by hand in several places (steps 1
and 7 exist because of this); `debian/install` shipped without `config.py`
and nobody noticed because the package had never been built and installed
for real (steps 3 and 4).

---

## 1. Set the version — once

```bash
VERSION=X.Y.Z
```

Bump it in all three places (grep afterwards; nothing tests a version string):

- `pyproject.toml` — `version = "$VERSION"`
- `voltaire/__init__.py` — `__version__ = "$VERSION"`
- `debian/changelog` — new top entry, correct trailer format, live `date -R`
  timestamp

```bash
grep -rn --include='*.toml' --include='*.py' -e "$VERSION" pyproject.toml voltaire/__init__.py
head -3 debian/changelog
```

All three must agree before anything else happens.

## 2. Commit the bump

Descriptive message, push, clean tree.

## 3. Build and actually verify the package

```bash
python3 -m unittest discover -s tests   # must pass before anything is built
dpkg-buildpackage -us -uc -b
```

Then prove the artifact, don't admire it:

```bash
# every module present? (config.py was once missing)
dpkg-deb -c ../voltaire_${VERSION}_all.deb | grep dist-packages/voltaire/

# launcher runs a real command? (1.1.4 shipped an unexpanded placeholder)
dpkg-deb --fsys-tarfile ../voltaire_${VERSION}_all.deb \
  | tar -xO ./usr/share/applications/voltaire.desktop | grep '^Exec='

# imports resolve from the package, not the repo
sudo dpkg -i ../voltaire_${VERSION}_all.deb
cd /tmp && env -u PYTHONPATH python3 -c "import voltaire; print(voltaire.__file__, voltaire.__version__)"

# the packaged app launches against a real database
/usr/bin/voltaire
```

The version printed must be $VERSION and the path must be
`/usr/lib/python3/dist-packages/`.

## 4. Checksum

```bash
cd .. && sha256sum voltaire_${VERSION}_all.deb > SHA256SUMS && sha256sum -c SHA256SUMS
```

The hash goes in the release notes below; the `SHA256SUMS` file gets attached
to the Release alongside the `.deb` (step 7), so users can run
`sha256sum -c SHA256SUMS` on their download.

## 5. Screenshots — only if the UI changed

Light mode, GNOME Screenshot **Window** mode (region captures bleed
background), all four retaken together at the same window size:
`dashboard.png`, `history.png`, `health.png`, `processes.png` →
`screenshots/`, commit.

## 6. Tag

```bash
git tag -a v${VERSION} -m "Voltaire ${VERSION}

<one line on what this release is>"
git push origin v${VERSION}
```

## 7. GitHub Release

Releases → Draft a new release → tag `v${VERSION}` → title `Voltaire ${VERSION}`
→ attach `voltaire_${VERSION}_all.deb` **and** `SHA256SUMS`.

Or from the command line, once the tag is pushed:

```bash
gh release create v${VERSION} voltaire_${VERSION}_all.deb SHA256SUMS \
  --title "Voltaire ${VERSION}" --notes-file notes.md
```

Body template — fill from this, never copy-paste a previous release's notes
(that is exactly how stale version strings escape):

```
<one paragraph: what changed in this release>

Install:
    sudo dpkg -i voltaire_${VERSION}_all.deb
    sudo apt-get install -f
    systemctl --user enable --now voltaire-daemon.service
    systemctl --user restart voltaire-daemon.service   # when upgrading

SHA-256: <from step 4>
```

## 8. Announce — optional, separate decision

The release is complete at step 7. Announcing is its own choice each time.

---

*The pre-release survey that preceded 1.1.4 lives in git history:
`git show b340af4:RELEASE.md`.*
