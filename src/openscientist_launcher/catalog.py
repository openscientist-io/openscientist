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
    GENOME = "genome"
    ONTOLOGY = "ontology"


@dataclass(frozen=True)
class PinnedFile:
    url: str
    size: int
    sha256: str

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


def received_bytes(entry: CatalogEntry, directory: Path) -> int:
    """How many of the entry's download bytes ``directory`` holds so far.

    A file counts in full once verified, and a genome's compressed file also
    once its decompressed FASTA exists, since the download then deletes it.
    """
    total = 0
    for pinned in entry.files:
        partial = directory / f"{pinned.name}{PARTIAL_SUFFIX}"
        done = [directory / pinned.name]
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

CATALOG_BY_KEY: dict[str, CatalogEntry] = {entry.key: entry for entry in CATALOG}
