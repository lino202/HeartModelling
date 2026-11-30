'''
Comment legend:
    # [MODIFIED] -> line or block that existed and has been changed
    # [NEW]      -> line or block added
    # [REMOVED]  -> code from the original that is no longer present (kept for the record)

Summary of changes with respect to the last ldrb_s1_getFacetFunction.py:
    1. Nearest neighbour with cKDTree (O(N log N)) instead of block-wise cdist (O(N*M)).
    2. Facet classification by vectorized indexing using the
       BoundaryMesh -> mesh mapping, instead of searching each vertex in the whole mesh
       (isMemberIdxsRowWise) inside a Pool.
    3. Consistency checks (OBJ-mesh distances, vertex mapping).

'''

import dolfin as df
import ldrb
import os
import argparse
import numpy as np
import meshio
import time
from scipy.spatial import cKDTree                       # [NEW]
import warnings   # [NEW]

# [NEW] Cores actually available to this process (honours SLURM, cgroups/taskset).
def available_cpus():
    if "SLURM_CPUS_PER_TASK" in os.environ:
        return int(os.environ["SLURM_CPUS_PER_TASK"])
    if hasattr(os, "sched_getaffinity"):  # Linux
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


# [NEW] Replaces getHugeNearest from utils.py. Returns (indices, distances) of the point
# in `tree` closest to each point in `query_pts`.
def nearest(query_pts, tree, workers):
    dist, idx = tree.query(query_pts, workers=workers)  # scipy >= 1.6
    return idx, dist

# [REMOVED] initGetFaceClass, getPoints and getFaceClass: searching each vertex of
# each facet in the whole mesh (O(facets x nodes)) is replaced by the
# vectorized indexing in the "Facet classification" block of main().


# [NEW] Per-block timing utility, for profiling without cProfile.
class Timer:
    def __init__(self):
        self.t = time.time()

    def lap(self, label):
        now = time.time()
        print("[{:>7.1f} s] {}".format(now - self.t, label))
        self.t = now


def main():
    # Define the input arguments for paths, domain and parallelism.
    parser = argparse.ArgumentParser(description="Options")
    parser.add_argument('--dataPath',      type=str, required=True, help='path to data')
    parser.add_argument('--domainType',    type=str, required=True, help='BiV (Biventricular) or LV')
    # [MODIFIED] The next three arguments are kept only so as not to break existing
    # launchers; they are no longer used. nProcesses now limits the KD-tree threads (0 = all).
    parser.add_argument('--nProcesses',    type=int, help='max threads for the KD-tree queries (0 = all available)', default=0)
    # [MODIFIED] default=None to detect whether the user passed them
    parser.add_argument('--chunksize',    type=int, default=None, help='(ignored, kept for compatibility)')
    parser.add_argument('--maxNumPoints', type=int, default=None, help='(ignored, kept for compatibility)')
    parser.add_argument('--tol',           type=float, help='tolerance to warn if OBJ points are not mesh nodes', default=1e-6)  # [NEW]
    args = parser.parse_args()

    timer = Timer()  # [NEW]

# [NEW] Warn about parameters that are no longer used
    unused = {
        '--chunksize':    args.chunksize,
        '--maxNumPoints': args.maxNumPoints,
    }
    for name, value in unused.items():
        if value is not None:
            warnings.warn(
                "El parámetro {} (valor {}) ya no es necesario y será ignorado: "
                "el vecino más cercano usa cKDTree y la clasificación de facetas está vectorizada."
                .format(name, value),
                UserWarning, stacklevel=2)

    # [NEW] Early validation of domainType (previously it failed after loading and computing).
    if args.domainType not in ("BiV", "LV"):
        raise ValueError("Wrong domainType parameter")

    # [NEW] The method uses global vertex indices: it is only valid in serial.
    if df.MPI.size(df.MPI.comm_world) > 1:
        raise RuntimeError("Este script solo es válido en serie (sin mpirun).")

    # [NEW] Threads for the KD-tree (-1 = all available in scipy).
    cpus = available_cpus()
    workers = cpus if args.nProcesses <= 0 else min(args.nProcesses, cpus)
    print("Hilos para el KD-tree: {}".format(workers))

    # Prepare the folder where the mesh and the facet function will be saved.
    outPath = os.path.join(args.dataPath, "mesh")
    os.makedirs(outPath, exist_ok=True)  # [MODIFIED] previously: if not os.path.exists(outPath): os.mkdir(outPath)

    # Read the volume mesh and get its exterior surface.
    mesh = df.Mesh()
    f = df.XDMFFile(df.MPI.comm_world, os.path.join(args.dataPath, "mesh", "tetmesh.xdmf"))
    f.read(mesh)
    df.info(mesh)
    bmesh = df.BoundaryMesh(mesh, "exterior", True)
    bmeshPoints = bmesh.coordinates()
    meshPoints = mesh.coordinates()  # [NEW] reused instead of calling mesh.coordinates() several times
    # Read the endocardial and epicardial surfaces from the OBJ files.
    endoLVMesh = meshio.read(os.path.join(args.dataPath, 'mesh', "lv_endo.obj"))
    endoLVPoints = endoLVMesh.points
    epiMesh = meshio.read(os.path.join(args.dataPath, 'mesh', "epi.obj"))
    epiPoints = epiMesh.points

    # Load the right-ventricle surface only for a biventricular geometry.
    if args.domainType == "BiV":
        endoRVMesh = meshio.read(os.path.join(args.dataPath, 'mesh', "rv_endo.obj"))
        endoRVPoints = endoRVMesh.points
    timer.lap("Lectura de malla y OBJ")  # [NEW]

    # [NEW] The mesh KD-tree is built once and reused in the 4 queries.
    meshTree = cKDTree(meshPoints)
    timer.lap("KD-tree de la malla")

    # Initialize all nodes without a class and assign the surface markers.
    markers = ldrb.utils.default_markers()
    all_markers = np.zeros((meshPoints.shape[0]))

    # [NEW] Maximum OBJ -> nearest-node distance, to detect OBJ points that do not
    # coincide with mesh nodes (e.g. if TetGen inserted nodes on the surface).
    def checkedNearest(name, pts):
        idx, dist = nearest(pts, meshTree, workers)
        print("{}: d.max = {:.3e} | nodos únicos {} / puntos {}".format(
            name, dist.max(), np.unique(idx).size, len(pts)))
        if dist.max() > args.tol:
            print("  AVISO: hay puntos de {} a más de tol={} de cualquier nodo; "
                  "la lógica de la base puede estar sobreestimada.".format(name, args.tol))
        return idx

    # IMPORTANT: the assignment order of the original is kept (each one overwrites the previous one).
    if args.domainType == "BiV":
        # [MODIFIED] previously: getHugeNearest(endoRVPoints, mesh.coordinates(), showMem=True, maxNumPoints=...)
        idxs = checkedNearest("rv_endo", endoRVPoints)
        all_markers[idxs] = markers["rv"]
    # [MODIFIED] previously: getHugeNearest(endoLVPoints, mesh.coordinates(), ...)
    idxs = checkedNearest("lv_endo", endoLVPoints)
    all_markers[idxs] = markers["lv"]
    # [MODIFIED] previously: getHugeNearest(epiPoints, mesh.coordinates(), ...)
    idxs = checkedNearest("epi", epiPoints)
    all_markers[idxs] = markers["epi"]

    # Exclude the endocardial and epicardial surfaces to identify the base.
    if args.domainType == "BiV":
        allMinusBase = np.concatenate((endoLVPoints, endoRVPoints, epiPoints), axis=0)
    else:  # LV (domainType already validated above)  [MODIFIED] previously: elif LV ... else: raise ValueError
        allMinusBase = np.concatenate((endoLVPoints, epiPoints), axis=0)

    # [MODIFIED] previously: getHugeNearest(allMinusBase, bmeshPoints, ...)
    bmeshTree = cKDTree(bmeshPoints)  # [NEW]
    idxs, _ = nearest(allMinusBase, bmeshTree, workers)
    basePoints = np.delete(bmeshPoints, idxs, axis=0)
    # [MODIFIED] previously: getHugeNearest(basePoints, mesh.coordinates(), ...)
    idxs, _ = nearest(basePoints, meshTree, workers)
    all_markers[idxs] = markers["base"]
    timer.lap("Marcadores de nodos")  # [NEW]

    # ------------------------------------------------------------------
    # Facet classification
    # [MODIFIED] Whole block. Previously: boundary_facets list, Pool with getFaceClass
    # (search of each vertex in the whole mesh with cdist) and assignment with ffun.array()[boundary_idxs] = res
    # ------------------------------------------------------------------
    tdim = mesh.topology().dim()
    # [NEW] Mappings from the BoundaryMesh to the volume mesh (no searches).
    vmap = bmesh.entity_map(0).array().astype(np.int64)         # bmesh vertex -> mesh vertex
    fmap = bmesh.entity_map(tdim - 1).array().astype(np.int64)  # bmesh cell -> mesh facet
    tri = vmap[bmesh.cells()]                                   # (n_boundary_facets, 3) mesh vertex indices

    # [NEW] Consistency check of the vertex mapping.
    assert np.allclose(meshPoints[vmap], bmeshPoints), \
        "La correspondencia de vértices BoundaryMesh -> malla no es coherente."

    ffun = df.MeshFunction("size_t", mesh, tdim - 1)
    ffun.set_all(0)
    # [NEW] Median of the 3 markers of each facet, vectorized (same rule as the original).
    ffun.array()[fmap] = np.median(all_markers[tri], axis=1).astype(int)
    timer.lap("Clasificación de facetas")  # [NEW]

    # [REMOVED] Commented-out loop from the original (already obsolete):
    # for f in tqdm(boundary_facets): ...

    # TODO here this mesh has wrong saving of cells as jacobian are changed drastically to have negative numbers,
    # now you can avoid this by using tetmesh.vtk from tetgen as final mesh and the point data definitions obtained from this
    # mesh as layers and fiber fields
    # (Unchanged: this problem comes from how XDMFFile.write reorders the cells and is not solved here.)
    # Save the mesh and the marker function in XDMF format.
    with df.XDMFFile(mesh.mpi_comm(), os.path.join(outPath, "mesh.xdmf")) as xdmf:
        xdmf.write(mesh)

    with df.XDMFFile(mesh.mpi_comm(), os.path.join(outPath, "ffun.xdmf")) as xdmf:
        xdmf.write(ffun)
    timer.lap("Escritura XDMF")  # [NEW]


if __name__ == '__main__':
    start = time.time()
    main()
    print("Total time was {} s".format(time.time() - start))