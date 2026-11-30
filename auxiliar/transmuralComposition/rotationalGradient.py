"""Create the rotational gradient for both LV and RV to be later used to obtain the AHA segments

Vectorised version: all mesh points are processed at once with NumPy instead of
one function call per point. Same command-line arguments and same outputs as before.
"""

import os
import argparse
import time
import sys

import meshio
import numpy as np
import pyvista as pv  # To get the edge loops
from scipy.spatial.distance import cdist


def rotationalGradientVectorized(normBasePlane, longAxisVector, pointCentroid, points):
    """Rotational value (radians, signed) for MANY points at once.

    normBasePlane   [a, b, c, d] of the base plane (ax + by + cz + d = 0)
    longAxisVector  Long axis vector (centroid -> apex)
    pointCentroid   Centroid of the basal edge loop (LV or RV)
    points          (N, 3) array of points (or a single (3,) point)

    Returns an (N,) array.
    """
    points = np.atleast_2d(np.asarray(points, dtype=float))
    plane = np.asarray(normBasePlane, dtype=float).ravel()
    nBase, dBase = plane[0:3], plane[3]
    L = np.asarray(longAxisVector, dtype=float).ravel()
    C = np.asarray(pointCentroid, dtype=float).ravel()

    # Normal of the plane containing the long axis and each point
    vectNormPoint = np.cross(L, points - C)                # (N, 3)

    # Angle between that plane and the base plane (via their normals)
    dotP = vectNormPoint @ nBase                           # (N,)
    magnNormPoint = np.linalg.norm(vectNormPoint, axis=1)  # (N,)
    magnNormPoint[magnNormPoint == 0] = 0.000001           # point on the long axis, avoid errors
    magnNormCentr = np.linalg.norm(nBase)

    cosVal = np.clip(dotP / (magnNormPoint * magnNormCentr), -1.0, 1.0)
    ang_aux = np.arccos(cosVal)

    # Side of the base plane decides the sign
    planePoint = points @ nBase + dBase
    rotationValue = np.where(planePoint > 0, ang_aux,
                             np.where(planePoint < 0, -ang_aux, 0.0))

    # Same warnings as before, but summarised instead of one line per point
    nanIdx = np.flatnonzero(np.isnan(ang_aux))
    if nanIdx.size:
        print('NaN Error Rotational: {} points, first indices {}'.format(nanIdx.size, nanIdx[:10]))
    zeroIdx = np.flatnonzero(~(planePoint > 0) & ~(planePoint < 0))
    if zeroIdx.size:
        print('Error Rotational (point on base plane, set to 0): {} points, first indices {}'.format(
            zeroIdx.size, zeroIdx[:10]))

    return rotationValue




def planeEquation(normal, pointsOnPlane):
    """Return [a, b, c, d] for the plane with the given normal, checking that the
    given points give a consistent d (same check as the original code)."""
    d_total = np.array([-1 * np.sum(normal * p) for p in pointsOnPlane])
    Y = cdist(np.reshape(d_total, (-1, 1)), np.reshape(d_total, (-1, 1)), 'euclidean')
    nDiff = np.sum((abs(Y) > (0.001 * abs(np.mean(d_total)))) * 1)

    if nDiff == 0:  # If all the same
        d2use = np.mean(d_total)
    elif nDiff == 4:  # Just one is different from the rest
        sys.exit("Error in 4")
    elif nDiff == 6:  # They are all very different between them
        sys.exit("Error in 6")
    else:
        sys.exit("Inconsistent plane d values: {}".format(d_total))

    return np.append(np.array(normal), np.array(d2use))


def main():
    parser = argparse.ArgumentParser(description="Options")
    parser.add_argument('--data_path', type=str, required=True, help='path to data')
    parser.add_argument('--mesh_name', type=str, required=True, help='Mesh to use. With surfaces')
    parser.add_argument('--domainType', type=str, required=True, help='BiV (Biventricular) or LV')
    parser.add_argument('--insert2Laplacians', action='store_true',
                        help='If called the layers/laplacians.vtk mesh is searched and the apex_base grad is added')
    args = parser.parse_args()

    filledMesh = meshio.read(os.path.join(args.data_path, "mesh", "mesh_{}.xdmf".format(args.mesh_name)))
    filledMeshPoint = filledMesh.points

    # ---------------- LV endo: basal centroid and apex ----------------
    LVEndoName = args.mesh_name + "_lv_endo.vtu"
    meshLV = pv.read(os.path.join(args.data_path, "mesh", LVEndoName))
    meshLVPoints = meshLV.points

    boundary_edgesLV = meshLV.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=False,
        feature_edges=False, manifold_edges=False)
    LVCentroid = np.reshape(boundary_edgesLV.points.mean(0), (-1, 3))  # Center of the basal edge
    disT2MeshLV = cdist(meshLVPoints, LVCentroid, 'euclidean')
    apexLVCoor = meshLVPoints[np.argmax(disT2MeshLV), :]  # Apex = farthest point from the center

    # ---------------- RV endo (BiV only) ----------------
    if args.domainType == "BiV":
        RVEndoName = args.mesh_name + "_rv_endo.vtu"
        meshRV = pv.read(os.path.join(args.data_path, "mesh", RVEndoName))
        meshRVPoints = meshRV.points

        boundary_edgesRV = meshRV.extract_feature_edges(
            boundary_edges=True, non_manifold_edges=False,
            feature_edges=False, manifold_edges=False)
        RVCentroid = np.reshape(boundary_edgesRV.points.mean(0), (-1, 3))
        disT2MeshRV = cdist(meshRVPoints, RVCentroid, 'euclidean')
        apexRVCoor = meshRVPoints[np.argmax(disT2MeshRV), :]
    else:  # If the mesh does not have an RV
        apexRVCoor = meshLVPoints[0, :]

    # ---------------- LV rotational ----------------
    v1LV = apexLVCoor - LVCentroid
    v2LV = RVCentroid - LVCentroid
    vectNormCentrLV = np.cross(v1LV, v2LV)  # a, b, c of the plane equation
    equationLV = planeEquation(vectNormCentrLV, [RVCentroid, apexLVCoor, LVCentroid])

    resultsLV = rotationalGradientVectorized(equationLV, v1LV, LVCentroid, filledMeshPoint)
    resultsLV = resultsLV.reshape(-1, 1, 1)  # same shape as the original output
    resultsLV = resultsLV + np.array(abs(np.min(resultsLV)))
    print([np.max(resultsLV), np.min(resultsLV)])

    # ---------------- RV rotational ----------------
    if args.domainType == "BiV":
        v1RV = apexRVCoor - RVCentroid
        v2RV = LVCentroid - RVCentroid
        vectNormCentrRV = np.cross(v1RV, -v2RV)  # negative v2RV: opposite direction of v2LV
        equationRV = planeEquation(vectNormCentrRV, [RVCentroid, apexRVCoor, RVCentroid])

        resultsRV = rotationalGradientVectorized(equationRV, v1RV, RVCentroid, filledMeshPoint)
        resultsRV = resultsRV.reshape(-1, 1, 1)
        resultsRV = resultsRV + np.array(abs(np.min(resultsRV)))
        print([np.max(resultsRV), np.min(resultsRV)])

        filledMesh.point_data["RVrotational"] = np.array(resultsRV)

    # ---------------- Save ----------------
    if args.insert2Laplacians:
        lapPath = os.path.join(args.data_path, "layers", "laplacians_{}.vtk".format(args.mesh_name))
        mesh_laplacians = meshio.read(lapPath)
        mesh_laplacians.point_data['LVrotational'] = np.array(resultsLV)
        if args.domainType == "BiV":
            mesh_laplacians.point_data['RVrotational'] = np.array(resultsRV)
        mesh_laplacians.write(lapPath)
    else:
        filledMesh.write(os.path.join(args.data_path, "layers", "rotational{}.vtk".format(args.mesh_name)))


if __name__ == '__main__':
    start = time.time()
    main()
    print("Total time was {} s".format(time.time() - start))
