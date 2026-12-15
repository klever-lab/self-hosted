# Usenet books

altHUB is the indexer: it supplies search results and NZB instructions. Frugal is
the provider: SABnzbd authenticates to its servers to retrieve the actual data.
The two accounts are independent. SABnzbd downloads, verifies, repairs and unpacks
jobs before publishing supported files to the Books inbox.

## Operator CLI

Use `./althub` from the checkout. It loads `althub_api_key` from the existing
private operator `usenet.json` and uses the repository's pinned dependencies.
It does not require cluster access for searches or cart changes.

```bash
./althub search "Asimov I Robot"
./althub files RELEASE_ID
./althub cart add RELEASE_ID
./althub cart remove RELEASE_ID
```

Copy `id` from a search result in place of `RELEASE_ID`. Search defaults to the
`ebook` (`7020`) category and one page of 20 results. Use `--category`,
`--limit 1..100`, and `--offset N` when needed.

Top-level `--category` aliases are `ebook` (`7020`, default), `books` (`7000`),
`all` (unfiltered), `tv` (`5000`), `movies` (`2000`), `audio` (`3000`),
`console` (`1000`), and `pc` (`4000`). Subcategory aliases use lowercase
hyphenated `<parent>-<sub-name>` slugs matching altHUB's `t=caps` IDs (also
listed in `./althub search --help`):

- `console`: `console-nds` (`1010`), `console-psp` (`1020`), `console-wii` (`1030`), `console-switch` (`1035`), `console-xbox` (`1040`), `console-xbox-360` (`1050`), `console-wiiware-vc` (`1060`), `console-xbox-360-dlc` (`1070`), `console-ps3` (`1080`), `console-xbox-one` (`1090`), `console-ps4` (`1100`)
- `movies`: `movies-foreign` (`2010`), `movies-other` (`2020`), `movies-sd` (`2030`), `movies-hd` (`2040`), `movies-uhd` (`2045`), `movies-bluray` (`2050`), `movies-3d` (`2060`)
- `audio`: `audio-mp3` (`3010`), `audio-video` (`3020`), `audio-audiobook` (`3030`), `audio-lossless` (`3040`), `audio-podcast` (`3050`)
- `pc`: `pc-0day` (`4010`), `pc-iso` (`4020`), `pc-mac` (`4030`), `pc-games` (`4050`)
- `tv`: `tv-foreign` (`5020`), `tv-sd` (`5030`), `tv-hd` (`5040`), `tv-uhd` (`5045`), `tv-other` (`5050`), `tv-sport` (`5060`), `tv-anime` (`5070`), `tv-documentary` (`5080`)
- `books`: `books-mags` (`7010`), `books-ebook` (`7020`), `books-comics` (`7030`)

Results include
sizes, posted dates and public details links. File formats come from the quoted
filenames in NZB metadata through the separate `files` command; release titles
are not treated as format evidence. An unparseable filename is reported without
a guessed format. The command does not check the book's contents or provider availability.

`files` fetches the NZB metadata and counts against altHUB's NZB-grab allowance;
it does not fetch the book payload from Frugal. The client follows NZB redirects
only within altHUB's HTTPS hosts. API keys and private download URLs are excluded
from output. All successful commands return JSON on stdout; operational errors
return JSON on stderr and exit 1. Invalid command arguments exit 2.

Cart add reports `added` or `already_present`. There are no automatic retries,
and a timed-out cart request may have succeeded; repeating an add will not create
another entry. Cart removal affects only the supplied release. Read the cart in
altHUB's website: its API does not expose the standard `t=cart` read operation.
If a cart RSS feed is enabled in a downloader, adding to that cart can trigger
its downloads. The CLI does not configure or enable feeds.

### Reuse audit

The existing NZBGet executable controls a downloader and has no indexer search or
cart commands. [clnns](https://github.com/dryes-old/clnns/blob/master/clnns.py)
provides a Python 3 search/download CLI but no cart API. The
[Newznab Python wrapper](https://github.com/gugahoi/newznab_python_wrapper/blob/master/client.py)
uses Python 2 syntax, defaults to HTTP, and sends `guid` where altHUB's cart API
requires `id`. [maybe-newznab-client](https://github.com/furbyhaxx/maybe-newznab-client/blob/master/src/client.rs)
is a Rust library with caps/search support and no cart command. The Python
[`nzb` package](https://pypi.org/project/nzb/) parses and edits NZBs but does not
provide indexer search or cart interaction.

None was verified as a drop-in replacement for this workflow. The small adapter
instead reuses `requests.Session` (the existing requests 2.34.2 dependency) for
HTTP, encoding, redirects and connection cleanup; `argparse`, `json`,
`urllib.parse` and `xml.etree.ElementTree` for parsing;
and the deployment manager's protected credential loader. It adds no dependency.
Only altHUB's endpoint, output fields, redirect host policy and
[Newznab API operations](https://newznab.readthedocs.io/en/latest/misc/api.html)
are application-specific.

## Selecting and importing books

Download an NZB from altHUB and add it through SABnzbd's **Add NZB** control,
selecting category `books`. EPUB is preferred for Kobo. The importer also accepts
KEPUB, PDF, MOBI, AZW3 and FB2 up to 200 MiB per file. Import does not convert formats.
Files in other categories, failed jobs and jobs still unpacking are ignored.

Every two minutes the Books sidecar reads SABnzbd's history, including older
pages, publishes new book files to OVH, and polls the altHUB cart. Calibre-Web
imports from the [shared inbox](media-imports.md).

Keep the `books` category's destination at `/downloads/complete/books`, with a
separate directory for each job. Preserve completed history until the sidecar
records the job in OVH. Inspect transfer and cart handling with:

```bash
kubectl -n sabnzbd logs deploy/sabnzbd -c books-inbox
```

SABnzbd's `/downloads` is temporary pod storage. Provider settings, queue
metadata, and history remain on the configuration claim. A pod replacement can
discard local partial downloads. An unfinished cart release remains in the cart
and can be submitted again after SABnzbd has recovered its queue.

## Frugal servers

The primary preset uses 10 connections and priority 0; the separate bonus preset
uses 5 connections and priority 1. Both require SSL with strict certificate
verification on port 563. Enter Frugal's normal account username and password,
test each server, and enable it. A lower-priority server is asked only when a
higher-priority server lacks an article. Frugal's bonus allowance is 1,000 GB per
calendar month; check the account's actual entitlement before changing limits.
See [Frugal's server settings](https://frugalusenet.com/server-locations/) and
[FAQ](https://frugalusenet.com/faq-support/).

SABnzbd connects over verified TLS directly to the provider. Its public egress is
limited to TCP 563 for Usenet and TCP 443 for HTTPS, plus cluster DNS. It runs
without the qBittorrent VPN sidecar or elevated capabilities.

## altHUB cart processing

Use the altHUB cart for books. The Books sidecar reads its private RSS feed with
delete-on-grab disabled and submits NZBs with stable release IDs. It checks
SABnzbd's queue and OVH receipts before submitting. A failed download stays in
the cart and has a 15-minute retry delay.

After publishing and verifying every book file, the sidecar writes a durable
receipt for the release and removes that exact cart entry. A failed cart removal
can be retried from its receipt. Manual jobs with no known release ID get a SABnzbd
job receipt. The initializer disables the corresponding built-in cart RSS feed
to keep a single poller. See [setup](../SETUP.md#usenet-setup) for credentials.
