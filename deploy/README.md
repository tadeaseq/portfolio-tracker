# Nasazení na server

Portfolio Tracker poběží na jednom malém serveru: **Oracle Cloud Always Free**, starý
notebook nebo Raspberry Pi – postup je pro všechny stejný. Otevřeš ho na
`https://portfolio.<tvůj-tailnet>.ts.net` z notebooku i z mobilu a každý merge do `main`
se nasadí sám přes GitHub Actions. Stojí to 0 Kč (Oracle Always Free, Tailscale
Personal, GitHub Actions u veřejného repa).

## Jak to funguje

```
tvůj notebook / mobil ──Tailscale (HTTPS)──▶ server
                                              tailscale serve ─▶ 127.0.0.1:8080  Caddy (proxy)
                                                                   ├─ /api/* ─▶ backend  (FastAPI, SQLite soubor)
                                                                   └─ /*     ─▶ frontend (Next.js)
GitHub: merge do main ─▶ CI ─▶ workflow Deploy ─▶ (Tailscale SSH) ─▶ deploy/deploy.sh <commit>
```

- Všechno běží v Dockeru (`deploy/compose.yml`). Data jsou jeden soubor
  `/var/lib/portfolio-tracker/portfolio.db`.
- **Do internetu není otevřené nic.** Aplikace zatím nemá přihlašování, takže ji smí
  vidět jen tvoje zařízení v Tailscale síti (tailnetu). Proto nikdy `tailscale funnel`
  ani otevírání portů.
- **Deploy** (`deploy/deploy.sh`): záloha databáze → build → start → kontrola, že
  aplikace odpovídá (backend, frontend i spojení mezi nimi). Když nová verze nejde
  sestavit, běžící verze se vůbec nezmění; když nenaběhne, vrátí se sama na předchozí.
  Nasadí jen commit, který je na `main`. Logy kontejnerů se rotují (3 × 10 MB), takže
  nezaplní disk.
- **Zálohy** (`deploy/backup.sh`): každou noc a před každým deployem, drží se posledních
  30, volitelně kopie mimo server. Obnova: `deploy/restore.sh`.
- Všechno se testuje v CI na x86 i ARM: `deploy/test-stack.sh` (deploy, nahrání CSV,
  záloha, obnova, release, který nejde sestavit, rozbitý release a návrat zpět) a
  `deploy/test-setup.sh` (celý `setup-server.sh` na čistém Ubuntu 24.04 jako na Oracle).

## 1. Tailscale (jednou, ~10 min)

1. Založ si účet na [tailscale.com](https://tailscale.com) (plán Personal je zdarma)
   a nainstaluj Tailscale na notebook a mobil.
2. **Access controls** (policy file) v admin konzoli – nahraď obsah tímto (nebo doplň
   do svého):

   ```jsonc
   {
     "tagOwners": {
       "tag:server": ["autogroup:admin"],
       "tag:ci":     ["autogroup:admin"]
     },
     "grants": [
       // tvoje zařízení smí všude, i na server
       {"src": ["autogroup:member"], "dst": ["*"], "ip": ["*"]},
       // GitHub Actions smí jen na SSH serveru, nic jiného v tailnetu nevidí
       {"src": ["tag:ci"], "dst": ["tag:server"], "ip": ["22"]}
     ],
     "ssh": [
       // CI se na server přihlásí jen jako uživatel deploy
       {"action": "accept", "src": ["tag:ci"], "dst": ["tag:server"], "users": ["deploy"]},
       // ty ze svých zařízení (občas potvrdíš v prohlížeči)
       {"action": "check", "src": ["autogroup:member"], "dst": ["tag:server"], "users": ["autogroup:nonroot", "root"]},
       {"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot", "root"]}
     ]
   }
   ```

3. **DNS** v admin konzoli: MagicDNS zapnuté (je výchozí) a **HTTPS Certificates →
   Enable** (jinak o to setup skript požádá odkazem).
4. **Přístup pro GitHub Actions** – *Settings → Trust credentials*:
   - doporučeno, bez tajného klíče: **Credential → OpenID Connect**, Issuer *GitHub*,
     Subject `repo:tadeaseq/portfolio-tracker:ref:refs/heads/main`, scope **Auth Keys**
     (write), tag `tag:ci` → *Generate*. Opiš **Client ID** a **Audience**.
   - nebo klasicky **OAuth client** se scope Auth Keys (write) a tagem `tag:ci` →
     **Client ID** a **Client secret**.

## 2. Server na Oracle Cloud (~20 min)

1. Registrace na [cloud.oracle.com](https://cloud.oracle.com) (Free Tier, chce kartu
   kvůli ověření). **Domovský region** nejde později změnit a Always Free stroje jdou
   vytvořit jen v něm – vyber nejbližší (třeba Frankfurt).
2. *Compute → Instances → Create instance*:
   - **Image:** Canonical Ubuntu 24.04
   - **Shape:** Ampere → `VM.Standard.A1.Flex`, 2 OCPU / 12 GB stačí s rezervou
     (musí mít štítek *Always Free-eligible*; aktuální limit uvidíš v konzoli)
   - **Networking:** výchozí VCN s veřejnou podsítí a veřejnou IPv4
   - **SSH key:** nahraj svůj veřejný klíč
   - Hláška *Out of host capacity* znamená, že ARM stroje jsou v regionu zrovna
     vyprodané – zkus to později, jinou availability domain nebo menší shape.
3. Připoj se a spusť setup:

   ```bash
   ssh ubuntu@<veřejná IP>
   git clone https://github.com/tadeaseq/portfolio-tracker.git
   sudo portfolio-tracker/deploy/setup-server.sh
   ```

   Skript nainstaluje Docker a Tailscale, vypíše **odkaz pro přihlášení do Tailscale**
   (otevři ho a přihlas se), nastaví zálohy, nasadí aktuální `main` a na konci vypíše
   adresu, např. `https://portfolio.tail1234.ts.net`. Spustit ho znovu je bezpečné.
   V aplikaci pak v panelu *Import* přidej účty (*+ Add account*: T212, XTB – každý
   měnový účet XTB zvlášť) a nahraj exporty.
4. Až to funguje přes Tailscale, **zavři veřejné SSH**: *Networking → Virtual cloud
   networks → tvoje VCN → Security Lists → Default* → smaž ingress pravidlo
   `0.0.0.0/0` TCP 22. Dál už jen `ssh ubuntu@portfolio` přes Tailscale.

## 3. GitHub (~3 min)

*Settings → Secrets and variables → Actions*:

| Typ | Název | Hodnota |
|---|---|---|
| Variable | `DEPLOY_HOST` | adresa ze setupu bez `https://`, např. `portfolio.tail1234.ts.net` |
| Secret | `TS_OAUTH_CLIENT_ID` | Client ID z kroku 1.4 |
| Secret | `TS_AUDIENCE` | Audience (u OpenID Connect) |
| Secret | `TS_OAUTH_SECRET` | Client secret (jen u OAuth clientu, místo `TS_AUDIENCE`) |

Vyzkoušej *Actions → Deploy → Run workflow*. Od té doby se každý push/merge do `main`
po zelené CI nasadí sám. Bez `DEPLOY_HOST` se deploy job jen přeskočí.

Každé ráno navíc workflow *Server check* (`deploy/check.sh`) ověří, že server běží,
aplikace odpovídá, noční záloha proběhla a disk není plný. Když něco nesedí – třeba
Oracle zastavil nečinnou instanci – **přijde ti e-mail od GitHubu** o neúspěšném běhu.

## Běžná obsluha (na serveru)

```bash
cd /opt/portfolio-tracker
alias dc='sudo -u deploy docker compose -f /opt/portfolio-tracker/deploy/compose.yml'

dc ps                          # co běží
dc logs -f backend             # logy (backend / frontend / proxy)
sudo -u deploy deploy/check.sh # je všechno v pořádku? (to samé dělá denní Server check)

# ruční deploy nejnovějšího main
sudo -u deploy git fetch origin && sudo -u deploy deploy/deploy.sh "$(sudo -u deploy git rev-parse origin/main)"
# návrat na starší commit (záměrně)
sudo -u deploy env ALLOW_OLDER=1 deploy/deploy.sh <celý sha commitu>

sudo -u deploy deploy/backup.sh pred-upgradem              # ruční záloha
ls -lt /var/backups/portfolio-tracker/                     # zálohy
sudo -u deploy deploy/restore.sh /var/backups/portfolio-tracker/<soubor>.db.gz
```

Zálohu si stáhneš k sobě i bez SSH: v aplikaci dole *Accounts & data → Download a backup
(.db)* (aktuální stav, `restore.sh` ho umí vrátit). Nebo ze serveru:
`scp deploy@portfolio:/var/backups/portfolio-tracker/<soubor>.db.gz .`

Nastavení serveru je v `/opt/portfolio-tracker/deploy/.env` (není v gitu). Soubory
v gitu na serveru neupravuj – deploy to odmítne, aby se změny potichu neztratily.

## Zálohy mimo server (doporučeno)

Záloha na stejném disku nepomůže, když zmizí celý server. Každou zálohu umí skript
poslat jinam přes [rclone](https://rclone.org) (Google Drive, OneDrive, Backblaze B2,
…):

```bash
sudo apt-get install -y rclone
sudo -u deploy rclone config      # např. remote "gdrive" (pro šifrování navrch remote typu crypt)
# v /opt/portfolio-tracker/deploy/.env:  RCLONE_REMOTE=gdrive:portfolio-backups
sudo -u deploy /opt/portfolio-tracker/deploy/backup.sh test
```

Jde o tvoje finanční data – vyber úložiště, kterému věříš, případně šifruj (`crypt`).

## Oracle: na co si dát pozor

- **Nečinné instance.** Oracle může Always Free instanci, která je 7 dní „nečinná“
  (95. percentil CPU pod 20 % a málo sítě i paměti), zastavit – předem pošle e-mail.
  Tahle aplikace většinu času nic nedělá, takže se to stát může. Data na disku
  zůstanou: instanci spustíš v konzoli (*Start*) a aplikace i Tailscale naběhnou samy.
  Trvalé řešení je převést účet na **Pay As You Go** – Always Free zdroje zůstanou
  zdarma a Oracle uvádí, že pak nečinné instance nezastavuje; platilo by se jen to, co
  přesáhne Always Free limity (nastav si *Budget* s upozorněním). Proto i zálohy mimo
  server.
- **Kapacita:** *Out of host capacity* se může objevit i při novém startu zastavené
  instance – pak zkusit později.
- Ubuntu na Oracle má vlastní firewall (iptables) – nic otevírat netřeba, Tailscale
  si vystačí s odchozím spojením.

## Přechod na notebook nebo Raspberry Pi

Stačí 64bitové Ubuntu, Debian nebo Raspberry Pi OS (64-bit) a ideálně 2 GB RAM a víc
(s 1 GB to jde díky swapu, jen build trvá déle). U Raspberry Pi je lepší SSD než SD
karta.

1. Na novém stroji `git clone …` a `sudo TS_HOSTNAME=portfolio-pi portfolio-tracker/deploy/setup-server.sh`
   (jméno v tailnetu musí být unikátní; nebo starý stroj nejdřív odeber z tailnetu
   a nech `portfolio`).
2. Data: na starém serveru `deploy/backup.sh presun`, soubor zkopíruj (`scp`) a na novém
   `deploy/restore.sh <soubor>`.
3. Na GitHubu přepiš `DEPLOY_HOST` na nové jméno.
4. Starý server vypni a odeber z tailnetu.

## Když něco nejde

| Problém | Příčina / řešení |
|---|---|
| E-mail „Server check failed“ | v logu běhu je seznam problémů; když nejde ani `tailscale ping`, server neběží (Oracle ho zastavil?) – spusť ho v konzoli |
| Deploy job je *skipped* | chybí proměnná `DEPLOY_HOST` |
| Krok Tailscale skončí chybou nebo timeoutem pingu | server neběží (Oracle ho zastavil?), nebo chybí `tag:ci` v policy / špatné credentials |
| `Permission denied` při SSH z Actions | v policy chybí pravidlo `ssh` pro `tag:ci` → `tag:server`, uživatel `deploy` |
| `tracked files … were changed by hand` | na serveru `sudo -u deploy git -C /opt/portfolio-tracker checkout -- .` |
| Deploy selhal a vrátil předchozí verzi | log je přímo v běhu Actions; na serveru `dc logs` |
| `only … MB free for Docker` | málo místa na disku: `sudo docker system prune` (smaže nepoužívané obrazy a cache buildu) |
| Adresa se neotevře | zařízení není přihlášené do Tailscale, nebo nejsou zapnuté HTTPS certifikáty |
