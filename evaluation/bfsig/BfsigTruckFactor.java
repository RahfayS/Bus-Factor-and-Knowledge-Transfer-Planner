import java.io.BufferedWriter;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import aserg.gtf.GitTruckFactor;
import aserg.gtf.model.LogCommitInfo;
import aserg.gtf.model.NewFileInfo;
import aserg.gtf.model.authorship.Developer;
import aserg.gtf.model.authorship.Repository;
import aserg.gtf.task.DOACalculator;
import aserg.gtf.task.NewAliasHandler;
import aserg.gtf.task.extractor.FileInfoExtractor;
import aserg.gtf.task.extractor.GitLogExtractor;
import aserg.gtf.task.extractor.LinguistExtractor;
import aserg.gtf.truckfactor.PrunedGreedyTruckFactor;
import aserg.gtf.truckfactor.TFInfo;
import aserg.gtf.util.FileInfoReader;
import aserg.gtf.util.LineInfo;

class BfsigTruckFactor {
    private static String encode(String value) {
        return Base64.getEncoder().encodeToString(value.getBytes(StandardCharsets.UTF_8));
    }

    public static void main(String[] args) throws Exception {
        String input = args[0] + "/";
        String name = args[1];
        Path targetFile = Path.of(args[2]);
        Path outputFile = Path.of(args[3]);
        GitTruckFactor.loadConfiguration();

        Map<String,List<LineInfo>> aliases = FileInfoReader.getFileInfo("repo_info/alias.txt");
        Map<String,List<LineInfo>> filters = FileInfoReader.getFileInfo("repo_info/filtered-files.txt");
        Method filter = GitTruckFactor.class.getDeclaredMethod("applyFilterFiles", List.class, List.class);
        filter.setAccessible(true);

        try (BufferedWriter output = Files.newBufferedWriter(outputFile)) {
            for (String folder : Files.readAllLines(targetFile)) {
                Map<String,LogCommitInfo> commits = new GitLogExtractor(input, name).execute();
                commits = new NewAliasHandler(aliases.get(name)).execute(name, commits);
                List<NewFileInfo> files = new FileInfoExtractor(input, name).execute();
                files = new LinguistExtractor(input, name).setNotLinguist(files);
                if (filters.containsKey(name)) {
                    filter.invoke(null, filters.get(name), files);
                }
                if (!folder.equals(".")) {
                    files.removeIf(file -> !file.getPath().startsWith(folder + "/"));
                }
                Repository scoped = new DOACalculator(input, name, commits.values(), files).execute();
                TFInfo prediction = new PrunedGreedyTruckFactor(GitTruckFactor.config.getMinPercentage()).getTruckFactor(scoped);

                Map<String,List<String>> authors = new HashMap<>();
                for (Map.Entry<String,LogCommitInfo> commit : commits.entrySet()) {
                    authors.computeIfAbsent(commit.getValue().getUserName(), key -> new ArrayList<>()).add(commit.getKey());
                }
                output.write(String.join("\t", "target", folder, Integer.toString(prediction.getTotalFiles()),
                        Integer.toString(prediction.getTf())));
                output.newLine();
                for (Developer developer : prediction.getTfDevelopers()) {
                    List<String> sha = authors.getOrDefault(developer.getNewUserName(), List.of());
                    sha.sort(String::compareTo);
                    output.write(String.join("\t", "developer", encode(developer.getName()),
                        encode(developer.getEmail()), String.join(",", sha)));
                    output.newLine();
                }
                output.flush();
            }
        }
    }
}
