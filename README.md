# DiCRA STAC Server

Scripts that read and fill the DiCRA data catalogue. The live catalogue is at [dicra.nabard.org/api-stac](https://dicra.nabard.org/api-stac/).

## Run it

You need Python 3.10 or later.

```bash
git clone https://github.com/dicra-commons/STAC-Server.git
cd STAC-Server
pip install requests python-dotenv boto3
python generate_catalog.py
```

This reads the live DiCRA catalogue and writes all its collections to `catalog.json`. No login is needed.

## Load your own layers

You need a STAC API that accepts new items, and an S3 bucket with the layers.

```bash
cp env.sample .env
python etl.py publish
```

Fill in `.env` before the second command:

| Name | Meaning |
|---|---|
| `STAC_API`, `STAC_TOKEN` | address of your STAC API and a token that may add items |
| `S3_BUCKET`, `S3_PREFIX` | bucket and folder with the layers |
| `ASSET_BASE_URL` | public address of the bucket |

Inside the folder, layers are read from `parameters-v3/raster/` and `parameters-v3/vector/`, and the state shapes from `boundary/india_state_boundary.geojson`. File names follow `data/mapping_v2.json`. S3 access uses the AWS login of your machine.

## Architecture

```mermaid
flowchart LR
    store[S3 bucket with DiCRA layers] -->|list files| etl[etl.py]
    map[data/mapping_v2.json] --> etl
    etl -->|collections and items| stac[DiCRA STAC API]
    stac --> gen[generate_catalog.py] --> cat[catalog.json]
```

## Technology stack

| Area | Used |
|---|---|
| Language | Python 3.10 or later |
| Libraries | requests, python-dotenv, boto3 |
| Catalogue | STAC 1.0 collections and items |
| Storage | Amazon S3 |

## Licence

The code is under the [MIT licence](LICENSE). Names, logos, fonts and third party data keep their own terms.
