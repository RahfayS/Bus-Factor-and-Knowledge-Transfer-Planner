set -eu
project=${REPOATLAS_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}
cd "$project/Truck-Factor/gittruckfactor"
"${GTF_JAVA:-java}" -Dfile.encoding=UTF-8 -cp 'target/gittruckfactor-1.0.jar:target/lib/*' "$project/evaluation/bus_factor/KnowledgeManifest.java" "$1" "$2" "$1/manifest.txt"
