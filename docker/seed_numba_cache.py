"""Fill NUMBA_CACHE_DIR with the code umap-learn and scanpy compile on first use.

Run while the executor image is built. Above 4096 points umap-learn switches
from exact to approximate neighbours, which compiles other functions.
"""

import anndata
import numpy as np
import scanpy as sc
import umap

rng = np.random.default_rng(0)
for points in (200, 5000):
    data = rng.normal(size=(points, 20)).astype(np.float32)
    for values in (data, data.astype(np.float64)):
        for metric in ("euclidean", "cosine", "correlation"):
            for random_state in (0, None):
                umap.UMAP(metric=metric, random_state=random_state, n_epochs=5).fit(values)
    adata = anndata.AnnData(data)
    sc.pp.neighbors(adata)
    sc.tl.umap(adata, maxiter=5)
