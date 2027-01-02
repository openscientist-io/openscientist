"""The reference catalog, public datasets the launcher downloads by entry key.

Each entry is pinned by URL, size and SHA-256, so a request names a key and
never a URL. The key is the version directory the download lands in.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

DOWNLOADS_DIR = ".downloads"
DOWNLOAD_MOUNT = "/download"
COMPLETE_MARKER = ".openscientist-complete"
PARTIAL_SUFFIX = ".part"
GZIP_SUFFIX = ".gz"


class Kind(StrEnum):
    FILES = "files"
    FILES_TREE = "files-tree"
    GENOME = "genome"
    ONTOLOGY = "ontology"


@dataclass(frozen=True)
class PinnedFile:
    url: str
    size: int
    sha256: str
    path: str | None = None

    @property
    def name(self) -> str:
        return PurePosixPath(urlsplit(self.url).path).name


@dataclass(frozen=True)
class CatalogEntry:
    """``disk_bytes`` bounds what the download occupies at its peak."""

    key: str
    slug: str
    name: str
    description: str
    agent_notes: str
    release: str
    licence: str
    source_url: str
    kind: Kind
    files: tuple[PinnedFile, ...]
    disk_bytes: int

    @property
    def download_bytes(self) -> int:
        return sum(pinned.size for pinned in self.files)


def genome_fasta_name(pinned: PinnedFile) -> str:
    """The plain FASTA a genome's compressed file decompresses to."""
    return pinned.name.removesuffix(GZIP_SUFFIX)


def pinned_relative_path(entry: CatalogEntry, pinned: PinnedFile) -> Path:
    """Return the safe relative path for a pinned file."""
    if entry.kind is not Kind.FILES_TREE or pinned.path is None:
        return Path(pinned.name)
    relative = PurePosixPath(pinned.path)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid pinned path {pinned.path!r}")
    return Path(*relative.parts)


def received_bytes(entry: CatalogEntry, directory: Path) -> int:
    """How many of the entry's download bytes ``directory`` holds so far.

    A file counts in full once verified, and a genome's compressed file also
    once its decompressed FASTA exists, since the download then deletes it.
    """
    total = 0
    for pinned in entry.files:
        relative = pinned_relative_path(entry, pinned)
        partial = directory / f"{relative}{PARTIAL_SUFFIX}"
        done = [directory / relative]
        if entry.kind is Kind.GENOME:
            done.append(directory / genome_fasta_name(pinned))
        try:
            total += partial.stat().st_size
            continue
        except FileNotFoundError:
            pass
        if any(path.exists() for path in done):
            total += pinned.size
    return total


_UCSC = "https://hgdownload.soe.ucsc.edu/goldenPath"
_GENCODE = "https://ftp.ebi.ac.uk/pub/databases/gencode"
_CLINVAR = "https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh38/archive_2.0/2026"
_OBO = "http://purl.obolibrary.org/obo/"
_OBO_IN_OWL = "http://www.geneontology.org/formats/oboInOwl#"

_REGION_READER = '''```python
def read_region(fasta, contig, start, end):
    """Bases start to end of contig, 1-based and inclusive."""
    with open(fasta + ".fai") as index:
        for line in index:
            name, length, offset, line_bases, line_bytes = line.split("\\t")
            if name == contig:
                break
        else:
            raise KeyError(contig)
    offset, line_bases, line_bytes = int(offset), int(line_bases), int(line_bytes)
    end = min(end, int(length))
    first = offset + (start - 1) // line_bases * line_bytes + (start - 1) % line_bases
    last = offset + (end - 1) // line_bases * line_bytes + (end - 1) % line_bases
    with open(fasta, "rb") as genome:
        genome.seek(first)
        return genome.read(last - first + 1).replace(b"\\n", b"").decode()


print(read_region("/datasets/{slug}/{fasta}", "chrM", 1, 60))
```'''


def _genome_notes(*, slug: str, assembly: str, fasta: str, fasta_bytes: int, sequences: str) -> str:
    reader = _REGION_READER.replace("{slug}", slug).replace("{fasta}", fasta)
    return f"""The UCSC {slug} assembly ({assembly}) as one plain FASTA file with its index.

Files in `/datasets/{slug}`:

- `{fasta}`, {fasta_bytes:,} bytes, 50 bases per line.
- `{fasta}.fai`, its samtools faidx index. Each line holds the sequence name, its length, the byte offset of its first base, the bases per line and the bytes per line.

Sequences use UCSC names. {sequences}

The sequence is soft-masked. Repeats found by RepeatMasker and Tandem Repeats Finder with a period of 12 or less are lower case, the rest is upper case, and gaps are N. Call `.upper()` before comparing bases.

The index gives any region at once, without reading the whole file. In the Python executor, with plain `open` and no Biopython or pysam:

{reader}
"""


def _ontology_notes(
    *,
    slug: str,
    title: str,
    owl: str,
    prefix: str,
    synonyms: str,
    extra: str,
    example: str,
) -> str:
    return f"""{title} as an Oxigraph store answering SPARQL, beside the published `{owl}` file in `/datasets/{slug}`.

Query it with the `sparql` language of `execute_code`, putting this line in the query:

```
# ENDPOINT: /datasets/{slug}
```

Python code opens the same store with `pyoxigraph.Store.read_only("/datasets/{slug}/oxigraph")`.

Its terms are OWL classes with IRIs `{_OBO}{prefix}_` followed by the number, so `{prefix}:0000001` is `<{_OBO}{prefix}_0000001>`. The file also carries terms it imports from other OBO ontologies under their own prefixes, so filter on the IRI when only {prefix} terms count.

- Labels are `rdfs:label`, with `rdfs:` = `http://www.w3.org/2000/01/rdf-schema#`.
- Definitions are `obo:IAO_0000115`, with `obo:` = `{_OBO}`.
- Synonyms are {synonyms}, and cross-references `oboInOwl:hasDbXref`, with `oboInOwl:` = `{_OBO_IN_OWL}`.
- The is-a hierarchy is `rdfs:subClassOf`. Other relations, such as part of (`obo:BFO_0000050`), are `owl:Restriction` nodes under `rdfs:subClassOf` with `owl:onProperty` and `owl:someValuesFrom`.
{extra}
The store holds the triples of the file and runs no OWL reasoning, so ancestors and descendants come from `rdfs:subClassOf+`.

Example:

```sparql
# ENDPOINT: /datasets/{slug}
PREFIX obo: <{_OBO}>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX oboInOwl: <{_OBO_IN_OWL}>
{example}
```
"""


_ALL_SYNONYMS = (
    "`oboInOwl:hasExactSynonym`, `oboInOwl:hasRelatedSynonym`, "
    "`oboInOwl:hasNarrowSynonym` and `oboInOwl:hasBroadSynonym`"
)

_GENCODE_NOTES = """GENCODE release {release} comprehensive gene annotation of {assembly} ({ensembl}), on the reference chromosomes only.

File in `/datasets/{slug}`: `{gtf}`, gzip-compressed GTF.

- Chromosomes are named {chromosomes}, matching the UCSC {ucsc} genome.
- The file opens with 5 header lines starting with `##`, then tab-separated rows of 9 columns: seqname, source (`HAVANA` or `ENSEMBL`), feature, start, end, score, strand, frame and attributes.
- Coordinates are 1-based and inclusive.
- Features are `gene`, `transcript`, `exon`, `CDS`, `UTR`, `start_codon`, `stop_codon` and `Selenocysteine`.
- Attributes are `key "value";` pairs, among them `gene_id` and `transcript_id` with a version suffix, `gene_type`, `gene_name`, `transcript_type`, `transcript_name` and `tag`, which repeats. `level` is unquoted.

It holds {rows:,} rows, so read it in chunks and keep the rows needed:

```python
import pandas as pd

columns = ["seqname", "source", "feature", "start", "end", "score", "strand", "frame", "attributes"]
chunks = pd.read_csv(
    "/datasets/{slug}/{gtf}", sep="\\t", header=None, names=columns,
    skiprows=5, compression="gzip", chunksize=500_000,
)
genes = pd.concat(chunk[chunk["feature"] == "gene"] for chunk in chunks)
genes["gene_name"] = genes["attributes"].str.extract(r'gene_name "([^"]+)"', expand=False)
genes["gene_type"] = genes["attributes"].str.extract(r'gene_type "([^"]+)"', expand=False)
print(len(genes), genes["gene_type"].value_counts().head())
```
"""

_CLINVAR_NOTES = """ClinVar's GRCh38 VCF of 2026-12-15, the dated archive copy.

Files in `/datasets/clinvar-grch38`:

- `clinvar_20261215.vcf.gz`, bgzip-compressed VCFv4.1, 4,625,190 records.
- `clinvar_20261215.vcf.gz.tbi`, its tabix index, read by htslib tools. The Python executor has no pysam, so it reads the VCF with pandas.

- Contigs are named `1` to `22`, `X`, `Y` and `MT`, without the `chr` of hg38 and GENCODE, plus 51 records on `NT_` and `NW_` accessions.
- `ID` is the ClinVar Variation ID. `QUAL` and `FILTER` are `.`, and the file has no samples.
- `INFO` keys include `ALLELEID`, `CLNSIG` (the aggregate germline classification), `CLNREVSTAT` (its review status), `CLNDN` (disease names), `CLNDISDB` (disease identifiers), `GENEINFO` (`symbol:gene id` pairs), `MC` (molecular consequences as `SO id|name`), `CLNVC` (variant type), `RS` (dbSNP id) and `ORIGIN`. Multiple values are separated by `|`, and spaces in names are written as `_`.
- The file opens with 44 meta lines starting with `##`, then the `#CHROM` header. `INFO` values contain `#`, so skip the meta lines instead of passing `comment="#"`.

```python
import pandas as pd

chunks = pd.read_csv(
    "/datasets/clinvar-grch38/clinvar_20261215.vcf.gz", sep="\\t", skiprows=44,
    compression="gzip", chunksize=500_000, dtype={"#CHROM": str},
)
pathogenic = pd.concat(
    chunk[chunk["INFO"].str.contains(r"(?:^|;)CLNSIG=Pathogenic(?:;|$)")] for chunk in chunks
)
pathogenic["gene"] = pathogenic["INFO"].str.extract(r"(?:^|;)GENEINFO=([^:;]+)", expand=False)
print(len(pathogenic), pathogenic["gene"].value_counts().head())
```
"""

_HG38_SEQUENCES = (
    "The 25 primary sequences are `chr1` to `chr22`, `chrX`, `chrY` and `chrM`. The other 430 "
    "are 42 unlocalized `chrN_..._random`, 127 unplaced `chrUn_...` and 261 alternate "
    "haplotype `chrN_..._alt` sequences. The alt sequences repeat regions of the primary "
    "chromosomes, so leave them out of genome-wide counts unless they are wanted."
)
_MM39_SEQUENCES = (
    "The 22 primary sequences are `chr1` to `chr19`, `chrX`, `chrY` and `chrM`. The other 39 "
    "are 18 unlocalized `chrN_..._random` and 21 unplaced `chrUn_...` sequences."
)

CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry(
        key="hg38-ucsc-2014-01",
        slug="hg38",
        name="Human genome hg38 (GRCh38)",
        description=(
            "The UCSC hg38 human reference assembly, GRCh38 with UCSC sequence names, "
            "soft-masked, as a plain FASTA file with a samtools index."
        ),
        agent_notes=_genome_notes(
            slug="hg38",
            assembly="GRCh38",
            fasta="hg38.fa",
            fasta_bytes=3_273_481_150,
            sequences=_HG38_SEQUENCES,
        ),
        release="2014-01",
        licence="No restrictions",
        source_url=f"{_UCSC}/hg38/bigZips/",
        kind=Kind.GENOME,
        files=(
            PinnedFile(
                url=f"{_UCSC}/hg38/bigZips/hg38.fa.gz",
                size=983_659_424,
                sha256="c1dd87068c254eb53d944f71e51d1311964fce8de24d6fc0effc9c61c01527d4",
            ),
        ),
        disk_bytes=4_500_000_000,
    ),
    CatalogEntry(
        key="mm39-ucsc-2020-09",
        slug="mm39",
        name="Mouse genome mm39 (GRCm39)",
        description=(
            "The UCSC mm39 mouse reference assembly, GRCm39 with UCSC sequence names, "
            "soft-masked, as a plain FASTA file with a samtools index."
        ),
        agent_notes=_genome_notes(
            slug="mm39",
            assembly="GRCm39",
            fasta="mm39.fa",
            fasta_bytes=2_782_787_884,
            sequences=_MM39_SEQUENCES,
        ),
        release="2020-09",
        licence="No restrictions",
        source_url=f"{_UCSC}/mm39/bigZips/",
        kind=Kind.GENOME,
        files=(
            PinnedFile(
                url=f"{_UCSC}/mm39/bigZips/mm39.fa.gz",
                size=870_543_764,
                sha256="e558d498b49ee50b2ae14262f65c55b0feae733e833d1f4f0da0c0b789fffe59",
            ),
        ),
        disk_bytes=3_850_000_000,
    ),
    CatalogEntry(
        key="gencode-human-v50",
        slug="gencode-human",
        name="GENCODE human gene annotation",
        description=(
            "GENCODE comprehensive gene annotation of the human genome GRCh38 as GTF, "
            "genes, transcripts, exons, CDS and UTRs on the reference chromosomes."
        ),
        agent_notes=_GENCODE_NOTES.format(
            release="50",
            assembly="the human genome GRCh38",
            ensembl="Ensembl 116",
            slug="gencode-human",
            gtf="gencode.v50.annotation.gtf.gz",
            chromosomes="`chr1` to `chr22`, `chrX`, `chrY` and `chrM`",
            ucsc="hg38",
            rows=11_242_714,
        ),
        release="v50",
        licence="Open, EMBL-EBI terms",
        source_url=f"{_GENCODE}/Gencode_human/release_50/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url=f"{_GENCODE}/Gencode_human/release_50/gencode.v50.annotation.gtf.gz",
                size=124_527_720,
                sha256="83fba3e9b03f0b8c958f3595c6c350adc55f468abf8b0e47b6d5284cfe13a453",
            ),
        ),
        disk_bytes=130_000_000,
    ),
    CatalogEntry(
        key="gencode-mouse-vm39",
        slug="gencode-mouse",
        name="GENCODE mouse gene annotation",
        description=(
            "GENCODE comprehensive gene annotation of the mouse genome GRCm39 as GTF, "
            "genes, transcripts, exons, CDS and UTRs on the reference chromosomes."
        ),
        agent_notes=_GENCODE_NOTES.format(
            release="M39",
            assembly="the mouse genome GRCm39",
            ensembl="Ensembl 116",
            slug="gencode-mouse",
            gtf="gencode.vM39.annotation.gtf.gz",
            chromosomes="`chr1` to `chr19`, `chrX`, `chrY` and `chrM`",
            ucsc="mm39",
            rows=8_423_335,
        ),
        release="vM39",
        licence="Open, EMBL-EBI terms",
        source_url=f"{_GENCODE}/Gencode_mouse/release_M39/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url=f"{_GENCODE}/Gencode_mouse/release_M39/gencode.vM39.annotation.gtf.gz",
                size=91_730_109,
                sha256="ef1e939e7cd622fcf9de20049ad42ee54c1adf2bfecfa20b45bf37cdc81c52c8",
            ),
        ),
        disk_bytes=100_000_000,
    ),
    CatalogEntry(
        key="clinvar-grch38-2026-12-15",
        slug="clinvar-grch38",
        name="ClinVar GRCh38 variants",
        description=(
            "ClinVar's variants on GRCh38 with their germline, oncogenicity and somatic "
            "classifications, as a VCF with its tabix index."
        ),
        agent_notes=_CLINVAR_NOTES,
        release="2026-12-15",
        licence="Public domain",
        source_url=f"{_CLINVAR}/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url=f"{_CLINVAR}/clinvar_20261215.vcf.gz",
                size=202_011_395,
                sha256="559c4c4f9cd354a0c99d502634a6420e8f3f93ca16e6265ce8abc59a030baa47",
            ),
            PinnedFile(
                url=f"{_CLINVAR}/clinvar_20261215.vcf.gz.tbi",
                size=611_564,
                sha256="289ad3faea7711ab9241d7e5a3de109260f21845d24e71f7a8c456723ad68010",
            ),
        ),
        disk_bytes=210_000_000,
    ),
    CatalogEntry(
        key="mondo-2026-12-01",
        slug="mondo",
        name="MONDO disease ontology",
        description=(
            "The Mondo Disease Ontology with its mappings to other disease vocabularies, "
            "queryable through SPARQL."
        ),
        agent_notes=_ontology_notes(
            slug="mondo",
            title="The Mondo Disease Ontology, release v2026-12-01,",
            owl="mondo.owl",
            prefix="MONDO",
            synonyms=_ALL_SYNONYMS,
            extra=(
                "- Mappings to other disease vocabularies are "
                "`skos:exactMatch`, with `skos:` = `http://www.w3.org/2004/02/skos/core#`.\n"
            ),
            example=(
                "SELECT ?disease ?label WHERE {\n"
                "  ?disease rdfs:subClassOf+ obo:MONDO_0005015 ;\n"
                "           rdfs:label ?label .\n"
                "} LIMIT 20"
            ),
        ),
        release="v2026-12-01",
        licence="CC BY 4.0",
        source_url="https://github.com/monarch-initiative/mondo/releases/tag/v2026-12-01",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url=(
                    "https://github.com/monarch-initiative/mondo/releases/download/"
                    "v2026-12-01/mondo.owl"
                ),
                size=255_221_836,
                sha256="69f592b242dd70e34b2903160265bace2db9873d32d7dc5f9357ee594774adba",
            ),
        ),
        disk_bytes=1_600_000_000,
    ),
    CatalogEntry(
        key="hpo-2026-12-09",
        slug="hpo",
        name="Human Phenotype Ontology",
        description=(
            "The Human Phenotype Ontology of phenotypic abnormalities in human disease, "
            "queryable through SPARQL."
        ),
        agent_notes=_ontology_notes(
            slug="hpo",
            title="The Human Phenotype Ontology, release v2026-12-09,",
            owl="hp.owl",
            prefix="HP",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?phenotype ?label ?synonym WHERE {\n"
                "  ?phenotype rdfs:subClassOf+ obo:HP_0001250 ;\n"
                "             rdfs:label ?label .\n"
                "  OPTIONAL { ?phenotype oboInOwl:hasExactSynonym ?synonym }\n"
                "} LIMIT 20"
            ),
        ),
        release="v2026-12-09",
        licence="HPO terms, free with attribution",
        source_url=(
            "https://github.com/obophenotype/human-phenotype-ontology/releases/tag/v2026-12-09"
        ),
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url=(
                    "https://github.com/obophenotype/human-phenotype-ontology/releases/"
                    "download/v2026-12-09/hp.owl"
                ),
                size=77_614_220,
                sha256="1cf2066da5a10927ba304843fc639043eebd8ebea866d999b2d859e936a28946",
            ),
        ),
        disk_bytes=350_000_000,
    ),
    CatalogEntry(
        key="go-2026-08-05",
        slug="go",
        name="Gene Ontology",
        description=(
            "The Gene Ontology of biological processes, molecular functions and cellular "
            "components, queryable through SPARQL."
        ),
        agent_notes=_ontology_notes(
            slug="go",
            title="The Gene Ontology, release 2026-08-05,",
            owl="go.owl",
            prefix="GO",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?process ?label ?definition WHERE {\n"
                "  ?process rdfs:subClassOf+ obo:GO_0006915 ;\n"
                "           rdfs:label ?label ;\n"
                "           obo:IAO_0000115 ?definition .\n"
                "} LIMIT 20"
            ),
        ),
        release="2026-08-05",
        licence="CC BY 4.0",
        source_url="https://release.geneontology.org/2026-08-05/",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url="https://release.geneontology.org/2026-08-05/ontology/go.owl",
                size=129_926_009,
                sha256="653ce47cd7b02304e67eb67c54d3be02ec5b0ba5e00eb7384dfa0da00f9682ec",
            ),
        ),
        disk_bytes=800_000_000,
    ),
    CatalogEntry(
        key="uberon-2026-11-05",
        slug="uberon",
        name="Uberon anatomy ontology",
        description=(
            "Uberon, the cross-species anatomy ontology of organs, tissues and body parts, "
            "queryable through SPARQL."
        ),
        agent_notes=_ontology_notes(
            slug="uberon",
            title="Uberon, release v2026-11-05,",
            owl="uberon.owl",
            prefix="UBERON",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?part ?label WHERE {\n"
                "  ?part rdfs:subClassOf ?restriction ;\n"
                "        rdfs:label ?label .\n"
                "  ?restriction <http://www.w3.org/2002/07/owl#onProperty> obo:BFO_0000050 ;\n"
                "               <http://www.w3.org/2002/07/owl#someValuesFrom> "
                "obo:UBERON_0002107 .\n"
                "} LIMIT 20"
            ),
        ),
        release="v2026-11-05",
        licence="CC BY 3.0",
        source_url="https://github.com/obophenotype/uberon/releases/tag/v2026-11-05",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url=(
                    "https://github.com/obophenotype/uberon/releases/download/"
                    "v2026-11-05/uberon.owl"
                ),
                size=96_362_958,
                sha256="e48e9e6516451be67a46efa156a39e5980d6b651fdcfc92b8de072b698e61600",
            ),
        ),
        disk_bytes=600_000_000,
    ),
    CatalogEntry(
        key="cl-2026-12-22",
        slug="cl",
        name="Cell Ontology",
        description="The Cell Ontology of cell types, queryable through SPARQL.",
        agent_notes=_ontology_notes(
            slug="cl",
            title="The Cell Ontology, release v2026-12-22,",
            owl="cl.owl",
            prefix="CL",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?cell ?label ?xref WHERE {\n"
                "  ?cell rdfs:subClassOf+ obo:CL_0000084 ;\n"
                "        rdfs:label ?label .\n"
                "  OPTIONAL { ?cell oboInOwl:hasDbXref ?xref }\n"
                "} LIMIT 20"
            ),
        ),
        release="v2026-12-22",
        licence="CC BY 4.0",
        source_url="https://github.com/obophenotype/cell-ontology/releases/tag/v2026-12-22",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url=(
                    "https://github.com/obophenotype/cell-ontology/releases/download/"
                    "v2026-12-22/cl.owl"
                ),
                size=74_931_556,
                sha256="186f66b7b5c184f8cea882b2aba290785ada5204795918a55482e70b96982fbd",
            ),
        ),
        disk_bytes=350_000_000,
    ),
    CatalogEntry(
        key="chebi-rel257",
        slug="chebi",
        name="ChEBI chemical entities",
        description=(
            "ChEBI, the ontology of chemical entities of biological interest with their "
            "structures, formulae and masses, queryable through SPARQL."
        ),
        agent_notes=_ontology_notes(
            slug="chebi",
            title="ChEBI, release 257,",
            owl="chebi.owl.gz",
            prefix="CHEBI",
            synonyms="`oboInOwl:hasExactSynonym` and `oboInOwl:hasRelatedSynonym`",
            extra=(
                "- Structures and masses use `chemrof:` = `https://w3id.org/chemrof/`, as "
                "`chemrof:smiles_string`, `chemrof:inchi_string`, `chemrof:inchi_key_string`, "
                "`chemrof:generalized_empirical_formula`, `chemrof:charge`, `chemrof:mass` and "
                "`chemrof:monoisotopic_mass`.\n"
                "- The OWL file is gzip-compressed.\n"
            ),
            example=(
                "PREFIX chemrof: <https://w3id.org/chemrof/>\n"
                "SELECT ?compound ?label ?smiles ?inchikey WHERE {\n"
                "  ?compound rdfs:subClassOf+ obo:CHEBI_33709 ;\n"
                "            rdfs:label ?label ;\n"
                "            chemrof:smiles_string ?smiles ;\n"
                "            chemrof:inchi_key_string ?inchikey .\n"
                "} LIMIT 20"
            ),
        ),
        release="rel257",
        licence="CC BY 4.0",
        source_url="https://ftp.ebi.ac.uk/pub/databases/chebi/archive/rel257/",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url="https://ftp.ebi.ac.uk/pub/databases/chebi/archive/rel257/ontology/chebi.owl.gz",
                size=67_906_511,
                sha256="49591364ed7223b4bc5dc2125ac174468a4a367ab224b8e5b200b12f02880007",
            ),
        ),
        disk_bytes=4_400_000_000,
    ),
)

_OPEN_TARGETS_OUTPUT = "https://ftp.ebi.ac.uk/pub/databases/opentargets/platform/26.12/output"

CATALOG = (
    *CATALOG,
    CatalogEntry(
        key="open-targets-26.12",
        slug="open-targets-26-12",
        name="Open Targets 26.12 Alzheimer compact subset",
        description=(
            "A compact Open Targets 26.12 Parquet subset for Alzheimer disease genetics, "
            "targets, drugs and clinical evidence."
        ),
        agent_notes="""A compact Open Targets 26.12 Parquet subset for Alzheimer disease research.

Files retain their output directory under `/datasets/open-targets-26-12`.
The subset contains association_overall_direct, target, drug_molecule,
clinical_indication, clinical_report, clinical_target, study, credible_set,
evidence_gwas_credible_sets, evidence_clinical_precedence, chembl_bioactivity
and drug_mechanism_of_action. Each Parquet file is pinned separately.

Open Targets uses Ensembl target identifiers, MONDO disease identifiers and
GRCh38 variants. Underlying source terms remain relevant even though the
platform licence is CC0.
""",
        release="26.12",
        licence="CC0 platform licence, underlying source terms remain relevant",
        source_url=f"{_OPEN_TARGETS_OUTPUT}/",
        kind=Kind.FILES_TREE,
        files=(
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00000.parquet",
                size=4781811,
                sha256="e7ad464493bfddca3318e6a5e2cd180793d47a26a163d8b8f11b098f9659cac5",
                path="association_overall_direct/part-00000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00001.parquet",
                size=4481073,
                sha256="1f40af9348bae1e71db3f3d325a4cf00c25935f089dcbd3b725a5d057a8cddd5",
                path="association_overall_direct/part-00001.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00002.parquet",
                size=5404263,
                sha256="04a56b1ecd9e91f6e038bb941f6856e6eff07a42f66d04d762560ee59148eae9",
                path="association_overall_direct/part-00002.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00003.parquet",
                size=4213426,
                sha256="a570b70a46e5bfeff125ecc43c10fe4055178d00a45ea93ecf230dc4e38f9bbf",
                path="association_overall_direct/part-00003.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00004.parquet",
                size=4618161,
                sha256="943cf0916249a6c6e4fa56610a678533919ef93a1eaa817c0438f33489c795de",
                path="association_overall_direct/part-00004.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00005.parquet",
                size=5307459,
                sha256="31260048d4e2f696401ed6fe9767fae0d787c75cf1f493f79cf54b8aa8d9c49b",
                path="association_overall_direct/part-00005.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00006.parquet",
                size=5311270,
                sha256="7be65674d56e792db0fcc473e7a2d168f5aac74dc42c90df494dc73b2ae1f8c7",
                path="association_overall_direct/part-00006.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00007.parquet",
                size=4881076,
                sha256="806349f620cf89a56094c534e53bcb5ad8551ade00a32472e0075f987876fdf2",
                path="association_overall_direct/part-00007.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00008.parquet",
                size=5995707,
                sha256="2918a973c2f4be96ea9cea341c015c96dc95221565bc63c634d5bd8a4ad98849",
                path="association_overall_direct/part-00008.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00009.parquet",
                size=4478532,
                sha256="5c004b5adb0a1cb0015d02bf0fa5168e360e969f5a1136308c5e31057b1a15b8",
                path="association_overall_direct/part-00009.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00010.parquet",
                size=5118152,
                sha256="ba3c93c786d641e85dc83cf5604747dc28fbc190f01c67480a8a3ca2607db978",
                path="association_overall_direct/part-00010.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00011.parquet",
                size=4935122,
                sha256="1ea7651a09db6330c9011306c3f779c14314caabd3f2c8a51bb15f2b06b37954",
                path="association_overall_direct/part-00011.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00012.parquet",
                size=5043959,
                sha256="1f5d9e5d533d2361ba1674f7ea2db4699a692be1e03fc0e270011153d31e080b",
                path="association_overall_direct/part-00012.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00013.parquet",
                size=5280541,
                sha256="5c59f1716f2a69b1ef411379a666a7bea39fd6baa1ae672bb1ccfb7896731218",
                path="association_overall_direct/part-00013.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00014.parquet",
                size=5195236,
                sha256="22965bc63fd1ad8a5160db9ebcdf1fbd9cf33fee844b3360d82c9ae5507ccd90",
                path="association_overall_direct/part-00014.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00015.parquet",
                size=4169339,
                sha256="3d59d1aa157e584928b939c7a4eb54a0b95ec8db0902d1d417c3a34a9909fac3",
                path="association_overall_direct/part-00015.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00016.parquet",
                size=5463826,
                sha256="5e82accac116a56fd4b2f0db88578795cbab3f5954e86275ff22c84d3a10f9e2",
                path="association_overall_direct/part-00016.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00017.parquet",
                size=5033091,
                sha256="f4976ee6632c377568073b576581d1c4bb345a118b8bbb3ded34d888daba9542",
                path="association_overall_direct/part-00017.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00018.parquet",
                size=5404590,
                sha256="7180ef1f87db6fdee05535ae22f8c32d8b7afdce39d35deba91c282dd8e219b1",
                path="association_overall_direct/part-00018.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00019.parquet",
                size=5138177,
                sha256="b2cf4b9abad825128bbfb36b056847101297174988eacdc26ef9106b8b57fd48",
                path="association_overall_direct/part-00019.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00020.parquet",
                size=5171005,
                sha256="a6d2c1a39203d160c9c85e5af0cadd87a142fc78f74026a6d2e3f87e99fd13b4",
                path="association_overall_direct/part-00020.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00021.parquet",
                size=4986933,
                sha256="a58906af7fd9e93ae8c42d53bec3efde66fc53bf9b5e2db74358004c94377967",
                path="association_overall_direct/part-00021.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00022.parquet",
                size=4559698,
                sha256="9fd8e4a33134e92a8d106809ab62c266e8d8e9f7fa9e9fb9f94211d94ffb8039",
                path="association_overall_direct/part-00022.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00023.parquet",
                size=5027402,
                sha256="e66e1936fb57b3693f87cad1bc10d8739076205123676a607f585a742715623b",
                path="association_overall_direct/part-00023.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00024.parquet",
                size=4690505,
                sha256="d2daf733f7962e4077ab5c530889633106534664f05cd9c44f390950d6c652dd",
                path="association_overall_direct/part-00024.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00025.parquet",
                size=5331324,
                sha256="2b56e4f66823d01baad1bfea307dc4258f4f4e0c2fd0925d8f13e6a70224ab31",
                path="association_overall_direct/part-00025.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00026.parquet",
                size=4726449,
                sha256="a8d062814733e4eb3ce23a252157fb5f16b7324b6ed594b43b9dcb2d61a1bd24",
                path="association_overall_direct/part-00026.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00027.parquet",
                size=5086718,
                sha256="af911b771cafaa23a866b08049b79cfd79d7c2c5fc0c08ad51949de4ec7ee097",
                path="association_overall_direct/part-00027.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00028.parquet",
                size=5407671,
                sha256="1663956eff766ae7095d2f88d29eb3d208cdd1265addc39f1a73f5c4684203d3",
                path="association_overall_direct/part-00028.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00029.parquet",
                size=5064947,
                sha256="77b40d576d7d14c89e0b56d688049d3436281ae33e35ae10f8c941c8cf210103",
                path="association_overall_direct/part-00029.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00030.parquet",
                size=4925860,
                sha256="b53f963badd1d7fb7106abf3b7eb375dec601ea8784d9bb24dff54c204b483a6",
                path="association_overall_direct/part-00030.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00031.parquet",
                size=4606769,
                sha256="7d6bc2188fd42c37e8d80d77df8d4ee5d646beb2ad85a35855530257909b9deb",
                path="association_overall_direct/part-00031.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00032.parquet",
                size=5590667,
                sha256="81c3659ad56c2bf145186cad546ba6b90a7f387a4fc6a20c7cf0534e69349e3e",
                path="association_overall_direct/part-00032.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00033.parquet",
                size=4710372,
                sha256="48a4849310398f2f7cfc52949ac3df86aa9433f6c2d25ef1c194a3e711473f3a",
                path="association_overall_direct/part-00033.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00034.parquet",
                size=4712117,
                sha256="70398f4e7a64ee915e4b4d1224da18aa83c59533b74cd1f9196241d75453d2f2",
                path="association_overall_direct/part-00034.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00035.parquet",
                size=4863607,
                sha256="1bd726196629eeeed7622624dc560a6431aaf862a3157496982585759bd6b6d9",
                path="association_overall_direct/part-00035.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00036.parquet",
                size=5864478,
                sha256="a6814d53748c334ff1e3e5f58dc527f43ff9ed9695fe6f995b2ff5d838985262",
                path="association_overall_direct/part-00036.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00037.parquet",
                size=5401374,
                sha256="cc180d23a70213e98a4006b741dccd7fe9fe0156c3363568a6ebc76ce71fc512",
                path="association_overall_direct/part-00037.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00038.parquet",
                size=5386293,
                sha256="6f4129113a313b385974518fa3faab62087d8b1a1da18679e6764c39392698e1",
                path="association_overall_direct/part-00038.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00039.parquet",
                size=5125508,
                sha256="907cfd072166d1a12e7bdcf7b1bceb8db45812c40d1ba1f17ee73f6669bdfa43",
                path="association_overall_direct/part-00039.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00040.parquet",
                size=5477817,
                sha256="17368b0dc1b38203dec1308ce1e55cb447ca8600a4f4b4662fab98facc170714",
                path="association_overall_direct/part-00040.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00041.parquet",
                size=5133013,
                sha256="483b2f6bf9e46a9b671347f263e8cc03866abde3769a45e2e30e8be394ac4b77",
                path="association_overall_direct/part-00041.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00042.parquet",
                size=5964845,
                sha256="58c11ffa283ddbe34b3c88e0a23504fa82f273aa0eff2510d83f1d0230894ee8",
                path="association_overall_direct/part-00042.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00043.parquet",
                size=5300134,
                sha256="d4fcdfe21ec0467465e5d2dacdf7bf762e771a0b13e4685af8c8e997671abc05",
                path="association_overall_direct/part-00043.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00044.parquet",
                size=5859496,
                sha256="359aa5e54ade7043d0896c6cf45718c1eefd0f7bc6f3f4936b45591731b29c98",
                path="association_overall_direct/part-00044.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00045.parquet",
                size=5944002,
                sha256="0748a25febc83f6cab99e16f183538879932f4b0c82b466ef1ca18238ebbd322",
                path="association_overall_direct/part-00045.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00046.parquet",
                size=4615092,
                sha256="578730bfca3d77accaa0d3db5040afd5e9eb72c9acf5c03ce5972ad127449d90",
                path="association_overall_direct/part-00046.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00047.parquet",
                size=5157818,
                sha256="c69f1592aff9d6ba65621d284004258ef9e8152db0d5160a0b30fb0b64b768a9",
                path="association_overall_direct/part-00047.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00048.parquet",
                size=6312594,
                sha256="9228ac86714bc48c7cf77a82169feb72d5b1700ac94b5d5ae21b820dc51b5fca",
                path="association_overall_direct/part-00048.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00049.parquet",
                size=5615777,
                sha256="44f789077274fabb1ea68759906b674ccdf4dec529e310b1fc51441752b178a2",
                path="association_overall_direct/part-00049.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00050.parquet",
                size=5372689,
                sha256="c8f842cb342fc14b7d24e16fbbe20082aa936b84e45301f0bbd6e332f9836422",
                path="association_overall_direct/part-00050.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00051.parquet",
                size=5772848,
                sha256="add427153aec8d82f9d385b9d4f2a8242d77cdfb96a9bb84cce15b6a07a12dc6",
                path="association_overall_direct/part-00051.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00052.parquet",
                size=5157575,
                sha256="25f011ed44255670b9a0a5c6d154956c3c80783843f41417c34a6dc2d38a3bc5",
                path="association_overall_direct/part-00052.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00053.parquet",
                size=5421057,
                sha256="4da370196fb677b0672085ad5a662617f5f45783dfd0737ee72ce77cfb4c4632",
                path="association_overall_direct/part-00053.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00054.parquet",
                size=4917198,
                sha256="44bcf172c0acd68bbbe693f819e48c0b678eb23a29b439807c3fe80afac8ba6f",
                path="association_overall_direct/part-00054.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00055.parquet",
                size=4449003,
                sha256="cb39e7494df84cbb973c9b43f1d598d92bd283fe56cb11f137f5ebe071bdc246",
                path="association_overall_direct/part-00055.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00056.parquet",
                size=5089782,
                sha256="8804fff8f505781035337aa61f5546762f7663a96e9d5632ef1caa3e240fe5f1",
                path="association_overall_direct/part-00056.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00057.parquet",
                size=5786761,
                sha256="3047e718495429cb7adbbf5f068ca614dc00ea7ff7a2defa90376e67c422793c",
                path="association_overall_direct/part-00057.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00058.parquet",
                size=5791895,
                sha256="1581abfc32576414608706644b363b9ebc880e5fe7622c0d943074543d4999dd",
                path="association_overall_direct/part-00058.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00059.parquet",
                size=5679560,
                sha256="88629030589d21585678c8d8b395cf402fcce54931ce3a9967c649ba36eec9c4",
                path="association_overall_direct/part-00059.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00060.parquet",
                size=5137092,
                sha256="1c354d377ac4883ec044301337ce584fe8b6e2420007113a839cf2f05d0a7e43",
                path="association_overall_direct/part-00060.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00061.parquet",
                size=5587132,
                sha256="beca8b7d89d07bb8961b67f314aa38012194b2fc680341cf8df4d16b42288ed6",
                path="association_overall_direct/part-00061.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00062.parquet",
                size=6426180,
                sha256="0d348bede7cac0c0d1d1a8bbce9d12fef642855906c6580e9d183c6d5be34202",
                path="association_overall_direct/part-00062.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/association_overall_direct/part-00063.parquet",
                size=5375049,
                sha256="6f709907342a5a03902e504facd35b83e495fe24c092838dcd755bd4339d674d",
                path="association_overall_direct/part-00063.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/chembl_bioactivity/00000000.parquet",
                size=36744615,
                sha256="70f1eed83e915051d64d59697a3446be73b97ce0eb3dee49b2655e68dc024671",
                path="chembl_bioactivity/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/chembl_bioactivity/00000001.parquet",
                size=1151071,
                sha256="2f1bc2a8c4bc3d0f685108292b84b7d434f9863a15fa505eadca6bde06f662ff",
                path="chembl_bioactivity/00000001.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/clinical_indication/00000000.parquet",
                size=4322753,
                sha256="9f452a149406509b9df29402ec9330e78939b59ca73ade33575e6ce35d226048",
                path="clinical_indication/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/clinical_report/00000000.parquet",
                size=58521656,
                sha256="22c7424a55a6562e49c496e5ad3f2e0c47a2c745dadddbe6a3bd5e11ea9f6aed",
                path="clinical_report/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/clinical_target/00000000.parquet",
                size=2688349,
                sha256="69a0d61e5a2725aa193d8aa29254b76362e07f6a66cbb5bd8166ddb218ce47e1",
                path="clinical_target/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/credible_set/00000000.parquet",
                size=354374079,
                sha256="64a580726d47fbc00931bf425c803f88ec0724e2874a1f786aadb9fca049da47",
                path="credible_set/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/drug_mechanism_of_action/00000000.parquet",
                size=433290,
                sha256="7372be5218a54be4b723656b897c52707493a22439e34a6460cd63e8e3f53789",
                path="drug_mechanism_of_action/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/drug_molecule/00000000.parquet",
                size=7005520,
                sha256="79ebd0a8f1f96c06ad6216828b83482a3223212230d50066c38f2ceb543661ce",
                path="drug_molecule/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/evidence_clinical_precedence/00000000.parquet",
                size=19109088,
                sha256="9f7d6e2d85de4b8c6e18780a2f10a0dd43eb116a8ed2ff2cf1e9c543d18249a4",
                path="evidence_clinical_precedence/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/evidence_gwas_credible_sets/00000000.parquet",
                size=192366255,
                sha256="2805a3e0ca5f48001cf0ae982878929d4045cd03e8e1a14c526ca48ac9a0d0c0",
                path="evidence_gwas_credible_sets/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/study/00000000.parquet",
                size=88832812,
                sha256="23e5824195fe8a3a501175f4752458d042ae020bd40360b9d8aaa2230b3fc086",
                path="study/00000000.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/study/00000001.parquet",
                size=22913092,
                sha256="d523dec8fa15c2753780b5f0b02e11001356fbcb14bbedd8c14789990df73703",
                path="study/00000001.parquet",
            ),
            PinnedFile(
                url=f"{_OPEN_TARGETS_OUTPUT}/target/00000000.parquet",
                size=21482174,
                sha256="ded9b23ddf20b8e9f8132d8e1afd6ac6997757503e6d766da8013d9cbecbd0cc",
                path="target/00000000.parquet",
            ),
        ),
        disk_bytes=1_200_000_000,
    ),
    CatalogEntry(
        key="gwas-gcst90704646",
        slug="gwas-gcst90704646",
        name="2026 consensus Alzheimer GWAS",
        description="The 2026 consensus Alzheimer GWAS GCST90704646 as a pinned variant table.",
        agent_notes="""The 2026 consensus Alzheimer GWAS GCST90704646.

The file `/datasets/gwas-gcst90704646/GCST90704646.tsv.gz` is gzip-compressed TSV with one variant per row.

Use chunks when loading it with pandas or polars. It is a European autosomal summary, so absence of a variant is not evidence of absence of an association.
""",
        release="2026",
        licence="CC0",
        source_url="https://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/GCST90704001-GCST90705000/GCST90704646/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url="https://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/GCST90704001-GCST90705000/GCST90704646/GCST90704646.tsv.gz",
                size=868_302_918,
                sha256="e6798895219dfa1fd374f4d7ad82720aa951b391c0d0b55ea2f7fba0932b5ab9",
            ),
        ),
        disk_bytes=2_700_000_000,
    ),
    CatalogEntry(
        key="pathway-identifiers-2026",
        slug="pathway-identifiers-2026",
        name="Pathway and identifier core pack",
        description=(
            "Reactome pathways, human and mouse GO annotations, HGNC identifiers and "
            "Alliance cross-species orthology."
        ),
        agent_notes="""Reactome 98 pathways, GO 2026-12-25 annotations, HGNC 2026-10-06 identifiers and Alliance 9.0.0 orthology.

The files are under `/datasets/pathway-identifiers-2026`.
- `ReactomePathways.gmt.zip`, a zip of GMT pathway files.
- `HUMAN-uniprot.gaf.gz` and `MOUSE-mod.gaf.gz`, gzip-compressed GAF annotations.
- `hgnc_complete_set_2026-10-06.txt`, tab-separated HGNC identifiers.
- `ORTHOLOGY-ALLIANCE_COMBINED_13.tsv.gz`, gzip-compressed Alliance orthology rows.

Use the identifier columns rather than assuming symbols are unique. GO annotations use GO and database object identifiers. For human to mouse pairs, filter `Gene1SpeciesTaxonID` and `Gene2SpeciesTaxonID` to `NCBITaxon:9606` and `NCBITaxon:10090`.
""",
        release="Reactome 98, GO 2026-12-25, HGNC 2026-10-06, Alliance 9.0.0",
        licence="Reactome CC0, GO CC BY 4.0, HGNC CC0, Alliance CC BY 4.0",
        source_url="https://download.alliancegenome.org/9.0.0/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url="https://download.reactome.org/98/ReactomePathways.gmt.zip",
                size=300_128,
                sha256="6056fcd95dc8f09740c8bb64c2765bea1386ce91b9b19cd10bcd45d30451805c",
            ),
            PinnedFile(
                url="https://release.geneontology.org/2026-12-25/annotations/gaf/HUMAN-uniprot.gaf.gz",
                size=12_208_066,
                sha256="5383d7b02c64ee9601525cc3837daf061f126c7ac053f1814335930b03416f75",
            ),
            PinnedFile(
                url="https://release.geneontology.org/2026-12-25/annotations/gaf/MOUSE-mod.gaf.gz",
                size=10_251_752,
                sha256="de385cdbd23ae000eae33bcba128bd161d59f33d155a5a8006a310f3a0537285",
            ),
            PinnedFile(
                url="https://storage.googleapis.com/public-download-files/hgnc/archive/archive/quarterly/tsv/hgnc_complete_set_2026-10-06.txt",
                size=16_973_125,
                sha256="8bf6f686e640dbc864a346484626953621b0500d900d26cd085a35c2782d725d",
            ),
            PinnedFile(
                url="https://download.alliancegenome.org/9.0.0/ORTHOLOGY-ALLIANCE/COMBINED/ORTHOLOGY-ALLIANCE_COMBINED_13.tsv.gz",
                size=15_302_140,
                sha256="977ad252878d25a6cf486a9054448feff0e308e83e2fe5d6e8b6ec31c45491d4",
            ),
        ),
        disk_bytes=100_000_000,
    ),
    CatalogEntry(
        key="string-intact-2026",
        slug="string-intact-2026",
        name="STRING and IntAct interaction pack",
        description=(
            "STRING 12.5 human protein links and aliases with IntAct Alzheimer "
            "interaction and mutation data."
        ),
        agent_notes="""STRING 12.5 human protein links and IntAct Alzheimer interaction data.

The files are under `/datasets/string-intact-2026`.
- four gzip-compressed STRING 12.5 tables for detailed links, physical links, protein info and aliases.
- `Alzheimers.zip`, an IntAct psiMITAB dataset archive.
- `mutations.tsv`, IntAct mutation annotations.

STRING link tables use `protein1`, `protein2` and `combined_score`. The info and alias tables use `#string_protein_id` as their key. IntAct zip contents need `zipfile` before parsing psiMITAB. Use the protein identifiers and aliases to join sources.
""",
        release="STRING 12.5, IntAct 2026-11-20",
        licence="CC BY 4.0",
        source_url="https://string-db.org/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url="https://stringdb-downloads.org/download/protein.links.detailed.v12.5/9606.protein.links.detailed.v12.5.txt.gz",
                size=103_004_268,
                sha256="2c447172e6440e77d019a19ebfc608b9fa9cac6501461b432868f0b0d359ba51",
            ),
            PinnedFile(
                url="https://stringdb-downloads.org/download/protein.physical.links.detailed.v12.5/9606.protein.physical.links.detailed.v12.5.txt.gz",
                size=9_087_654,
                sha256="1afece499d2508d46148f647a245b5fd4e9de89b63b64665331c8bdf8622224a",
            ),
            PinnedFile(
                url="https://stringdb-downloads.org/download/protein.info.v12.5/9606.protein.info.v12.5.txt.gz",
                size=1_970_090,
                sha256="144de4b0d98c6a7dfde6ddc2591cf88657f27b989eadff4f501450c3ed1f0f1c",
            ),
            PinnedFile(
                url="https://stringdb-downloads.org/download/protein.aliases.v12.5/9606.protein.aliases.v12.5.txt.gz",
                size=19_777_800,
                sha256="b65f730b993ed0c1bd72edf4565d3d425db42861101b29699704810e8f125680",
            ),
            PinnedFile(
                url="https://ftp.ebi.ac.uk/pub/databases/intact/2026-11-20/psimitab/datasets/Alzheimers.zip",
                size=55_637_628,
                sha256="c141aa91564dbc975156e2b10d808b7978cb13bba9f62c4f2ed5d2bd6b3958b7",
            ),
            PinnedFile(
                url="https://ftp.ebi.ac.uk/pub/databases/intact/2026-11-20/various/mutations.tsv",
                size=33_676_305,
                sha256="f7fb93d31c2031e59cd2d6213fe76c21d4106c09949051d85b19387029360bf5",
            ),
        ),
        disk_bytes=300_000_000,
    ),
    CatalogEntry(
        key="alliance-models-9.0.0",
        slug="alliance-models-9-0-0",
        name="Alliance mouse models and phenotypes",
        description="Alliance Alzheimer disease mouse models, alleles and phenotype annotations.",
        agent_notes="""Alliance mouse disease models, alleles and phenotype annotations.

The files are under `/datasets/alliance-models-9-0-0`.
- `DISEASE-ALLIANCE_COMBINED_13.tsv.gz`, gzip-compressed disease model rows from Alliance 9.0.0.
- `1.0.2.5_AGM_MGI_0.json.gz`, gzip-compressed JSON allele data from Alliance 9.0.0.
- `1.0.2.5_PHENOTYPE_MGI_0.json.gz`, gzip-compressed JSON phenotype data from Alliance 9.1.0.

For exact Alzheimer disease mouse model rows, filter `DOtermName` to `Alzheimer's disease`, `Taxon` to `NCBITaxon:10090` and `DBobjectType` to `affected_genomic_model`. These rows contain 167 distinct model IDs from 138 references. Join allele and phenotype records by their primary identifiers. Use MP and ADO terms from the separate ontology entries for phenotype interpretation.
""",
        release="9.0.0 disease and AGM, 9.1.0 phenotype",
        licence="CC BY 4.0",
        source_url="https://download.alliancegenome.org/",
        kind=Kind.FILES,
        files=(
            PinnedFile(
                url="https://download.alliancegenome.org/9.0.0/DISEASE-ALLIANCE/COMBINED/DISEASE-ALLIANCE_COMBINED_13.tsv.gz",
                size=8_426_452,
                sha256="8d674d45e4c588fd2210b4559eda2c0ee129593bc665019d6e79f429f55ef6ec",
            ),
            PinnedFile(
                url="https://download.alliancegenome.org/9.0.0/AGM/MGI/1.0.2.5_AGM_MGI_0.json.gz",
                size=2_543_350,
                sha256="75b11ed400f242b6687f482a71d651e50b7bd802982507b23327844702f9d213",
            ),
            PinnedFile(
                url="https://download.alliancegenome.org/9.1.0/PHENOTYPE/MGI/1.0.2.5_PHENOTYPE_MGI_0.json.gz",
                size=20_914_930,
                sha256="bd4ce7f0a13e4f3265ef44d6fe3e4812dc40f71e5c5640d69f739be64d832221",
            ),
        ),
        disk_bytes=50_000_000,
    ),
    CatalogEntry(
        key="mp-2026-12-17",
        slug="mp",
        name="Mammalian Phenotype Ontology",
        description="The Mammalian Phenotype Ontology, queryable through SPARQL.",
        agent_notes=_ontology_notes(
            slug="mp",
            title="The Mammalian Phenotype Ontology, release 2026-12-17,",
            owl="mp.owl",
            prefix="MP",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?phenotype ?label WHERE { ?phenotype rdfs:subClassOf+ "
                "obo:MP_0000001 . ?phenotype rdfs:label ?label } LIMIT 20"
            ),
        ),
        release="2026-12-17",
        licence="CC BY 4.0",
        source_url="https://purl.obolibrary.org/obo/mp/releases/2026-12-17/",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url="https://purl.obolibrary.org/obo/mp/releases/2026-12-17/mp.owl",
                size=84_453_380,
                sha256="3cc69ea7ef09604f36eefc120db6c83f41efcf292bae53bebee6b4be88e71572",
            ),
        ),
        disk_bytes=500_000_000,
    ),
    CatalogEntry(
        key="ado-2023-09-20",
        slug="ado",
        name="Alzheimer's Disease Ontology",
        description="The Alzheimer's Disease Ontology, queryable through SPARQL.",
        agent_notes=_ontology_notes(
            slug="ado",
            title="The Alzheimer's Disease Ontology, release 2023-09-20,",
            owl="ado.owl",
            prefix="ADO",
            synonyms=_ALL_SYNONYMS,
            extra="",
            example=(
                "SELECT ?symptom ?label WHERE { ?symptom rdfs:subClassOf+ "
                "obo:ADO_0000001 . ?symptom rdfs:label ?label } LIMIT 20"
            ),
        ),
        release="2023-09-20",
        licence="CC BY 4.0",
        source_url="https://purl.obolibrary.org/obo/ado/releases/2023-09-20/",
        kind=Kind.ONTOLOGY,
        files=(
            PinnedFile(
                url="https://purl.obolibrary.org/obo/ado/releases/2023-09-20/ado.owl",
                size=5_492_309,
                sha256="f1346333924d304d2e9a827a859626ed2151481ae4345ff8d9d10fffe802c312",
            ),
        ),
        disk_bytes=100_000_000,
    ),
)

CATALOG_BY_KEY: dict[str, CatalogEntry] = {entry.key: entry for entry in CATALOG}
